# -*- coding: utf-8 -*-
"""
网页端最小化后台刷课引擎（基于原生 Chrome DevTools Protocol WebSocket）。

增强特性：
- 线程安全：所有 CDP send/recv 均由 RLock 串行保护，杜绝多线程并发读写同一 socket 卡死；
- 自动断线重连：WebSocket 异常断开时自动按 tab_id / 关键字重连；
- 智能跨章节切下一集：支持自定义选择器、右上角 `>` 翻页图标按钮、关键词按钮、
  以及左侧课程目录树扁平遍历（完美支持跨章节跳转，如雨课堂/超星/智慧树等）；
- 后台防卡死唤醒：检测视频意外暂停时自动点击播放按钮或 video.play() 恢复。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import random
import socket
import struct
import threading
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional


# 整卷（同页多题）识别、按题定位选项/填空框、填写和交卷共用的页面侧工具。
# 注意：这段 JS 会被原样拼进两个不同的 evaluate 脚本，不能依赖外部变量。
_PAPER_KIT_JS = r"""
const __csPaperKit = (() => {
  const norm = (s) => String(s == null ? '' : s).replace(/\u00a0/g, ' ').replace(/\r/g, '')
    .split('\n').map((x) => x.replace(/[ \t]+/g, ' ').trim()).filter(Boolean).join('\n').trim();
  const clsOf = (el) => {
    try { return typeof el.className === 'string' ? el.className : (el.getAttribute && el.getAttribute('class')) || ''; }
    catch (e) { return ''; }
  };
  const collectDocs = () => {
    const docs = [document];
    for (let i = 0; i < docs.length && i < 24; i++) {
      const d = docs[i];
      let frames = [];
      try { frames = Array.from(d.querySelectorAll('iframe')); } catch (e) {}
      for (const f of frames) {
        try {
          const cd = f.contentDocument;
          if (cd && cd.documentElement && !docs.includes(cd)) docs.push(cd);
        } catch (e) {}
      }
    }
    return docs;
  };
  const isVisible = (el) => {
    if (!el || !el.getBoundingClientRect) return false;
    try {
      const win = (el.ownerDocument && el.ownerDocument.defaultView) || window;
      const st = win.getComputedStyle(el);
      if (st && (st.display === 'none' || st.visibility === 'hidden' || st.visibility === 'collapse')) return false;
    } catch (e) {}
    try {
      const r = el.getBoundingClientRect();
      return r.width > 2 && r.height > 2;
    } catch (e) { return false; }
  };
  const excludedRe = /(?:^|[-_ ])(?:sidebar|catalog|outline|nav|menu|tree|catalog|answer-card|answer-sheet|discussion|comment|transcript|caption|subtitle|guide)(?:$|[-_ A-Z])/i;
  const isExcluded = (el) => {
    let p = el;
    for (let depth = 0; p && p.nodeType === 1 && depth < 14; depth++) {
      const tag = String(p.tagName || '').toUpperCase();
      if (tag === 'BODY' || tag === 'HTML') break;
      if (tag === 'ASIDE' || tag === 'NAV') return true;
      if (excludedRe.test(clsOf(p))) return true;
      p = p.parentElement;
    }
    return false;
  };
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const optionSelector = [
    '.el-radio', '.el-checkbox', '[role="radio"]', '[role="checkbox"]', 'label', 'li',
    '[class*="option-item"]', '[class*="optionItem"]', '[class*="option_item"]',
    '[class*="choice-item"]', '[class*="choiceItem"]', '[class*="answer-item"]', '.option',
  ].join(',');
  const ancestorSelector = [
    'label', 'li', '[role="radio"]', '[role="checkbox"]', '[class*="option"]', '[class*="Option"]',
    '[class*="choice"]', '[class*="Choice"]', '[class*="answer-item"]', '[class*="answerItem"]',
  ].join(',');
  const optionChecked = (opt) => {
    try { if (opt.inp && opt.inp.checked) return true; } catch (e) {}
    const n = opt.node;
    const txt = clsOf(n) + ' ' + clsOf(n.parentElement);
    if (/(^|\s)(is-checked|checked|is-active|active|selected|is-selected|is-check)(\s|$)/.test(txt)) return true;
    try {
      if (n.getAttribute('aria-checked') === 'true' || n.getAttribute('aria-selected') === 'true') return true;
    } catch (e) {}
    return false;
  };
  const extractOptions = (container) => {
    const inputNodes = [];
    const inputMap = new Map();
    let inputs = [];
    try { inputs = Array.from(container.querySelectorAll('input[type="radio"],input[type="checkbox"]')); } catch (e) {}
    for (const inp of inputs) {
      let node = null;
      try { node = inp.closest(ancestorSelector); } catch (e) {}
      if (!node || node === container || !container.contains(node)) node = inp.parentElement;
      if (!node || node === container || !container.contains(node)) continue;
      if (!isVisible(node) || isExcluded(node)) continue;
      if (!inputNodes.includes(node)) {
        inputNodes.push(node);
        inputMap.set(node, inp);
      }
    }
    let nodes = inputNodes;
    if (nodes.length < 2) {
      let raw = [];
      try { raw = Array.from(container.querySelectorAll(optionSelector)).filter((n) => n !== container && isVisible(n) && !isExcluded(n)); } catch (e) {}
      const deep = raw.filter((n) => !raw.some((o) => o !== n && n.contains(o)));
      nodes = deep;
    }
    const out = [];
    const seenLabels = new Set();
    for (let i = 0; i < nodes.length && out.length < 14; i++) {
      const node = nodes[i];
      let rawText = '';
      try { rawText = norm(node.innerText || node.textContent || '').replace(/\n+/g, ' ').trim(); } catch (e) {}
      if (rawText.length > 300) continue;
      if (!rawText) {
        // 判断题选项可能只有图标字体（√ / ×）没有文字，例如雨课堂：
        // <label class="el-radio"><i class="el-icon-check"></i></label>。补成“对/错”避免整题漏识别。
        let iconCls = '';
        try {
          const icon = node.querySelector('i, svg, [class*="icon"]');
          iconCls = icon ? clsOf(icon) : '';
          if (!iconCls) {
            const html = String(node.innerHTML || '').slice(0, 1600);
            if (/icon-check|check-mark|√|✓|✔/.test(html)) iconCls = 'el-icon-check';
            else if (/icon-close|icon-cross|close-mark|×|✗|✕/.test(html)) iconCls = 'el-icon-close';
          }
        } catch (e) {}
        if (/check/i.test(iconCls) && !/close|uncheck/i.test(iconCls)) rawText = '对';
        else if (/close|cross/i.test(iconCls)) rawText = '错';
        else continue;
      }
      let label = String.fromCharCode(65 + out.length);
      let text = rawText;
      let m = rawText.match(/^([A-Ha-h])(?:[\.、．:：\)）]\s*|\s+)(.*)$/s);
      if (!m && /^[A-Ha-h]$/.test(rawText)) { m = [rawText, rawText, '']; }
      if (m) {
        label = m[1].toUpperCase();
        text = String(m[2] || '').trim();
      }
      if (seenLabels.has(label)) continue;
      seenLabels.add(label);
      let inp = inputMap.get(node) || null;
      if (!inp) {
        try { inp = node.matches('input[type="radio"],input[type="checkbox"]') ? node : node.querySelector('input[type="radio"],input[type="checkbox"]'); } catch (e) {}
      }
      const opt = { label, text, rawText, node, inp };
      opt.checked = optionChecked(opt);
      out.push(opt);
    }
    return out;
  };
  const extractTextInputs = (container) => {
    let list = [];
    try { list = Array.from(container.querySelectorAll('textarea, input[type="text"], input[type="number"], input:not([type])')); } catch (e) {}
    return list.filter((inp) => {
      if (!isVisible(inp) || isExcluded(inp) || inp.disabled || inp.readOnly) return false;
      const hint = clsOf(inp) + ' ' + (inp.getAttribute('placeholder') || '') + ' ' + (inp.getAttribute('name') || '');
      return !/(search|搜索|comment|评论|chat|消息)/i.test(hint);
    });
  };
  const hasVisualMedia = (container) => {
    let media = [];
    try { media = Array.from(container.querySelectorAll('img, canvas, video')); } catch (e) {}
    return media.some((el) => {
      if (!isVisible(el)) return false;
      try {
        const r = el.getBoundingClientRect();
        if (el.tagName === 'IMG') return r.width >= 60 && r.height >= 40;
        return r.width >= 120 && r.height >= 100;
      } catch (e) { return false; }
    });
  };
  const detectType = (text, opts, ti) => {
    const head = text.slice(0, 160);
    if (/多选题|多项选择|不定项/.test(head)) return 'multiple';
    if (/单选题|单项选择/.test(head)) return 'single';
    if (/判断题|判断正误/.test(head)) return 'judge';
    if (/填空题|填空/.test(head)) return 'fill';
    if (/简答题|论述题|问答题|名词解释|计算题|编程题|综合题|应用题|案例分析/.test(head)) return 'text';
    if (opts.length >= 2) {
      const hasCheck = opts.some((o) => o.inp && o.inp.type === 'checkbox') || opts.some((o) => /checkbox/i.test(clsOf(o.node)));
      return hasCheck ? 'multiple' : 'single';
    }
    return ti.length ? 'fill' : 'text';
  };
  const questionSelector = [
    '.subject-item', '[class*="subject-item"]', '[class*="subjectItem"]',
    '.question-item', '[class*="question-item"]', '[class*="questionItem"]',
    '[class*="exam-question"]', '[class*="paper-question"]', '[class*="quiz-question"]',
    '.problem-item', '[class*="problem-item"]', '.exercise-item', '[class*="exercise-item"]',
    '.topic-item', '[class*="topic-item"]', '.quiz-item', '[class*="TiMu"]',
    '[data-question-id]', '[data-questionid]', '[data-qid]', '.question', '.subject',
  ].join(',');
  const scanQuestions = () => {
    const docs = collectDocs();
    const typeRe = /(单选题|多选题|判断题|填空题|简答题|论述题|问答题|名词解释|计算题|编程题|综合题|应用题|案例分析题|单项选择|多项选择)/g;
    const valid = [];
    const seenEls = new Set();
    for (const d of docs) {
      let nodes = [];
      try { nodes = Array.from(d.querySelectorAll(questionSelector)); } catch (e) {}
      for (const el of nodes) {
        if (seenEls.has(el)) continue;
        seenEls.add(el);
        const tag = String(el.tagName || '').toUpperCase();
        if (tag === 'BODY' || tag === 'HTML') continue;
        if (!isVisible(el) || isExcluded(el)) continue;
        const text = norm(el.innerText || '');
        if (text.length < 8 || text.length > 9000) continue;
        const opts = extractOptions(el);
        const ti = extractTextInputs(el);
        const markers = text.match(typeRe) || [];
        if (markers.length > 1) continue;
        const head = text.slice(0, 180);
        const looksNumbered = /^(\d+\s*[\.、．)]|[（(]\s*\d+\s*[)）])/.test(text);
        const textMarker = /填空|简答|论述|问答|名词|计算|编程|综合|应用|案例/.test(head);
        const isChoice = opts.length >= 2;
        const isTextQ = ti.length > 0 && textMarker;
        if (!isChoice && !isTextQ) continue;
        if (!isChoice && !markers.length && !looksNumbered) continue;
        const type = detectType(text, opts, ti);
        valid.push({ el, text, opts, ti, type });
      }
    }
    const leaves = valid.filter((v) => !valid.some((o) => o !== v && v.el.contains(o.el)));
    const records = [];
    const seenKeys = new Set();
    for (const v of leaves) {
      const lines = v.text.split('\n').map((x) => x.replace(/[ \t]+/g, ' ').trim()).filter(Boolean);
      let stemEnd = -1;
      const firstLabel = v.opts.length ? v.opts[0].label : '';
      if (firstLabel) {
        let re = null;
        try { re = new RegExp('^' + firstLabel + '(?:[\\s\\.、．:：\\)）]|$)'); } catch (e) {}
        for (let i = 1; i < lines.length; i++) {
          if (re && re.test(lines[i])) { stemEnd = i; break; }
        }
      }
      if (stemEnd < 0 && v.opts.length && v.opts[0].rawText && v.opts[0].rawText.length < 80) {
        for (let i = 1; i < lines.length; i++) {
          // 只接受整行相等：图标判断题的 rawText 是单字“对/错”，若用 startsWith，
          // 题干恰好以“对/错”开头（如“对引用的操作…”）会被误当成选项行而截掉题干。
          if (lines[i] === v.opts[0].rawText) { stemEnd = i; break; }
        }
      }
      const stem = stemEnd > 0 ? lines.slice(0, stemEnd).join('\n').trim() : v.text;
      const key = (stem + '|' + v.opts.map((o) => o.label + o.text).join('|')).replace(/\s+/g, '').slice(0, 360);
      if (!key || seenKeys.has(key)) continue;
      seenKeys.add(key);
      records.push({
        el: v.el, text: v.text, opts: v.opts, ti: v.ti, type: v.type, stem,
        media: hasVisualMedia(v.el),
      });
    }
    records.forEach((r, i) => { r.index = i + 1; });
    return records;
  };
  const publicRecord = (r) => {
    const options = r.opts.map((o) => {
      const checked = optionChecked(o);
      return { label: o.label, text: o.text, checked: !!checked };
    });
    let values = [];
    try { values = r.ti.map((inp) => String(inp.value || '').trim()); } catch (e) {}
    return {
      index: r.index,
      type: r.type,
      stem: r.stem,
      options,
      blanks: r.ti.length,
      current_text_values: values.filter((x) => x.length > 0),
      current_selection: options.filter((o) => o.checked).map((o) => o.label),
      answered: options.some((o) => o.checked) || values.some((x) => x.length > 0),
      has_visual_media: !!r.media,
    };
  };
  const paper = () => {
    const docs = collectDocs();
    const records = scanQuestions();
    const questions = records.map(publicRecord);
    const allText = docs.map((d) => { try { return d.body ? d.body.innerText || '' : ''; } catch (e) { return ''; } }).join('\n');
    let expected = 0;
    let m = allText.match(/\/\s*(\d+)\s*题/);
    if (!m) m = allText.match(/(?:共|总共|共计)\s*(\d+)\s*(?:道)?(?:小)?题/);
    if (m) expected = parseInt(m[1], 10) || 0;
    let submitLabel = '';
    try {
      const btns = docs.flatMap((d) => Array.from(d.querySelectorAll('button, [role="button"], .el-button, a')))
        .filter((el) => isVisible(el) && !isExcluded(el) && !el.disabled);
      for (const want of ['交卷', '提交试卷', '提交答卷', '完成考试']) {
        const hit = btns.find((el) => norm(el.innerText || el.textContent || '').replace(/\s+/g, '') === want);
        if (hit) { submitLabel = want; break; }
      }
    } catch (e) {}
    const isPaper = questions.length >= 2;
    return {
      is_paper: isPaper,
      question_count: questions.length,
      expected_count: expected,
      incomplete: isPaper && expected > 0 && questions.length < expected,
      questions,
      submit_label: submitLabel,
      fingerprint: questions.map((q) => String(q.index) + ':' + q.stem.replace(/\s+/g, '').slice(0, 28)).join('|').slice(0, 1200),
    };
  };
  return { norm, clsOf, collectDocs, isVisible, isExcluded, sleep, optionChecked, scanQuestions, publicRecord, paper };
})();
"""


class SimpleWebSocket:
    """面向本地 CDP (ws://127.0.0.1:...) 的精简阻塞式 WebSocket 客户端。"""

    def __init__(self, ws_url: str, timeout: float = 8.0) -> None:
        parsed = urllib.parse.urlparse(ws_url)
        if parsed.scheme != "ws":
            raise ValueError(f"仅支持 ws:// 本地调试协议，收到: {ws_url}")
        self.host = parsed.hostname or "127.0.0.1"
        self.port = parsed.port or 80
        self.path = parsed.path or "/"
        if parsed.query:
            self.path += "?" + parsed.query
        self.sock = socket.create_connection((self.host, self.port), timeout=timeout)
        self.sock.settimeout(timeout)
        self._buf = bytearray()
        self._handshake()

    def _handshake(self) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {self.path} HTTP/1.1\r\n"
            f"Host: {self.host}:{self.port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("CDP WebSocket 握手意外关闭")
            resp += chunk
        head_bytes, leftover = resp.split(b"\r\n\r\n", 1)
        if leftover:
            self._buf.extend(leftover)
        header_block = head_bytes.decode("latin1")
        if "101" not in header_block.splitlines()[0]:
            raise ConnectionError(f"CDP WebSocket 握手失败: {header_block.splitlines()[0]}")
        expected = base64.b64encode(
            hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest()
        ).decode("ascii")
        if expected not in header_block:
            raise ConnectionError("CDP WebSocket Accept 校验失败")

    def send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask_key = os.urandom(4)
        length = len(payload)
        header = bytearray([0x81])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise ConnectionError("CDP WebSocket 连接已断开")
            self._buf.extend(chunk)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def recv_text(self) -> str:
        fragments: List[bytes] = []
        while True:
            b1, b2 = self._recv_exact(2)
            fin = (b1 & 0x80) != 0
            opcode = b1 & 0x0F
            masked = (b2 & 0x80) != 0
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else None
            data = self._recv_exact(length)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 0x8:
                raise ConnectionError("CDP WebSocket 已关闭")
            if opcode == 0x9:
                self._send_pong(data)
                continue
            if opcode == 0xA:
                continue
            fragments.append(data)
            if fin:
                return b"".join(fragments).decode("utf-8", errors="replace")

    def _send_pong(self, payload: bytes) -> None:
        mask_key = os.urandom(4)
        header = bytearray([0x8A, 0x80 | len(payload)])
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def close(self) -> None:
        try:
            self.sock.close()
        except Exception:
            pass


class WebCDPBackend:
    """线程安全、支持断线自动重连与跨章节切集的 CDP 网页刷课后端。"""

    def __init__(self, cdp_port: int = 9222) -> None:
        self.cdp_port = int(cdp_port or 9222)
        self.ws: Optional[SimpleWebSocket] = None
        self.target: Optional[Dict[str, Any]] = None
        self._last_tab_id: str = ""
        self._last_keyword: str = ""
        self._cmd_id = 0
        self._ws_lock = threading.RLock()
        self._keepalive_script_registered: bool = False
        self._keepalive_active: bool = True
        self._force_mute: bool = False
        self._mute_script_id: Optional[str] = None
        # 拟人化：真实鼠标轨迹 + 随机按压时长（由引擎按 humanize 开关同步）
        self.humanize: bool = True
        self._mouse_x: Optional[float] = None
        self._mouse_y: Optional[float] = None

    @staticmethod
    def list_tabs(cdp_port: int = 9222, keyword: str = "") -> List[Dict[str, Any]]:
        url = f"http://127.0.0.1:{int(cdp_port)}/json/list"
        try:
            with urllib.request.urlopen(url, timeout=2.5) as resp:
                raw = json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception:
            return []
        tabs: List[Dict[str, Any]] = []
        all_real_tabs: List[Dict[str, Any]] = []
        kw = (keyword or "").strip().lower()
        for item in raw:
            if item.get("type") != "page":
                continue
            ws_url = item.get("webSocketDebuggerUrl")
            if not ws_url:
                continue
            title = str(item.get("title") or "")
            page_url = str(item.get("url") or "")
            entry = {
                "id": item.get("id", ""),
                "title": title,
                "url": page_url,
                "ws_url": ws_url,
            }
            if not page_url.startswith(("edge://", "chrome://", "about:")):
                all_real_tabs.append(entry)
            if kw and kw not in title.lower() and kw not in page_url.lower():
                continue
            tabs.append(entry)
        # 若按关键字过滤为空（例如搜中文“u校园”但网页标题是英文“Unipus”），自动回退返回全部真实标签页，防止 AI 误以为没开网页而重复打开新页
        if kw and not tabs and all_real_tabs:
            return all_real_tabs
        return tabs

    def connect(self, tab_id: str = "", title_keyword: str = "") -> Dict[str, Any]:
        with self._ws_lock:
            tabs = self.list_tabs(self.cdp_port)
            if not tabs:
                raise RuntimeError(
                    f"未在端口 {self.cdp_port} 发现可用的浏览器标签页。请先运行 启动调试版Edge.bat 打开调试浏览器。"
                )
            chosen = None
            if tab_id:
                for t in tabs:
                    if t["id"] == tab_id:
                        chosen = t
                        break
            if chosen is None and title_keyword:
                kw = title_keyword.lower()
                for t in tabs:
                    if kw in t["title"].lower() or kw in t["url"].lower():
                        chosen = t
                        break
            if chosen is None:
                # 优先挑选非新建标签页的真实网页
                for t in tabs:
                    if not t["url"].startswith(("edge://", "chrome://", "about:")):
                        chosen = t
                        break
            if chosen is None:
                chosen = tabs[0]

            self._last_tab_id = chosen["id"]
            self._last_keyword = title_keyword or ""
            self.disconnect()
            self.ws = SimpleWebSocket(chosen["ws_url"], timeout=8.0)
            self.target = chosen
            self._keepalive_script_registered = False
            self._mute_script_id = None
            self._send_raw("Page.enable")
            self._send_raw("Runtime.enable")
            self.enable_background_keepalive(active=self._keepalive_active)
            if self._force_mute:
                self.set_force_mute(True)
            return chosen

    def reconnect(self) -> Dict[str, Any]:
        return self.connect(tab_id=self._last_tab_id, title_keyword=self._last_keyword)

    def disconnect(self) -> None:
        with self._ws_lock:
            if self.ws is not None:
                self.ws.close()
                self.ws = None

    def _send_raw(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        if self.ws is None:
            raise RuntimeError("尚未连接网页端 CDP 标签页")
        self._cmd_id += 1
        cid = self._cmd_id
        prev_timeout = self.ws.sock.gettimeout()
        eff_timeout = max(2.0, float(timeout)) if timeout is not None else max(8.0, float(prev_timeout or 8.0))
        deadline = time.monotonic() + eff_timeout
        try:
            self.ws.sock.settimeout(eff_timeout)
            self.ws.send_text(json.dumps({"id": cid, "method": method, "params": params or {}}))
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError(f"CDP {method} 响应超时（>{eff_timeout:.1f}s）")
                self.ws.sock.settimeout(max(0.5, rem))
                raw = self.ws.recv_text()
                msg = json.loads(raw)
                if msg.get("id") == cid:
                    if "error" in msg:
                        raise RuntimeError(f"CDP {method} 失败: {msg['error']}")
                    return msg.get("result", {})
        finally:
            if self.ws is not None:
                try:
                    self.ws.sock.settimeout(prev_timeout)
                except Exception:
                    pass

    def send(
        self,
        method: str,
        params: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        retry_on_timeout: bool = True,
    ) -> Dict[str, Any]:
        """线程安全的 CDP 请求：断线自动重连一次，超时按需决定是否重发以避免有副作用脚本被重复执行。"""
        with self._ws_lock:
            if self.ws is None and (self._last_tab_id or self._last_keyword or self.target):
                self.reconnect()
            try:
                return self._send_raw(method, params, timeout=timeout)
            except (TimeoutError, socket.timeout):
                if not retry_on_timeout:
                    raise
                self.reconnect()
                return self._send_raw(method, params, timeout=timeout)
            except (ConnectionError, OSError):
                # 自动重连一次
                self.reconnect()
                return self._send_raw(method, params, timeout=timeout)

    def evaluate(
        self,
        expression: str,
        await_promise: bool = True,
        timeout: Optional[float] = None,
    ) -> Any:
        # awaitPromise 脚本可能包含页面操作副作用，超时不盲目重连重跑；同时给予足够响应时间避免长脚本误超时
        eff_timeout = timeout if timeout is not None else (20.0 if await_promise else 10.0)
        res = self.send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
            timeout=eff_timeout,
            retry_on_timeout=False,
        )
        if "exceptionDetails" in res:
            desc = res["exceptionDetails"].get("text", "JS execution error")
            raise RuntimeError(f"页面脚本异常: {desc}")
        return res.get("result", {}).get("value")

    @staticmethod
    def _build_keepalive_js(active: bool = True) -> str:
        active_js = "true" if active else "false"
        return f"""
        (() => {{
          const installOnWindow = (win) => {{
            try {{
              if (!win || !win.document) return;
              const doc = win.document;
              win.__dshCourseSkipAutoResume = {active_js};
              if (!win.__dshCourseSkipKeepalive) {{
                win.__dshCourseSkipKeepalive = true;
                win.__dshLastUserActTs = 0;

                const markUserAct = (e) => {{
                  if (e && e.isTrusted) win.__dshLastUserActTs = Date.now();
                }};
                win.addEventListener('pointerdown', markUserAct, true);
                win.addEventListener('keydown', markUserAct, true);

                try {{ Object.defineProperty(doc, 'hidden', {{ get: () => false, configurable: true }}); }} catch (e) {{}}
                try {{ Object.defineProperty(doc, 'visibilityState', {{ get: () => 'visible', configurable: true }}); }} catch (e) {{}}
                try {{ Object.defineProperty(doc, 'webkitHidden', {{ get: () => false, configurable: true }}); }} catch (e) {{}}
                try {{ Object.defineProperty(doc, 'webkitVisibilityState', {{ get: () => 'visible', configurable: true }}); }} catch (e) {{}}
                try {{ doc.hasFocus = () => true; }} catch (e) {{}}
                try {{ doc.onvisibilitychange = null; }} catch (e) {{}}
                try {{ doc.onwebkitvisibilitychange = null; }} catch (e) {{}}
                try {{ win.onblur = null; }} catch (e) {{}}

                const blockEvent = (e) => {{
                  if (win.__dshCourseSkipAutoResume) {{
                    e.stopImmediatePropagation();
                  }}
                }};
                for (const ev of ['visibilitychange', 'webkitvisibilitychange', 'pagehide']) {{
                  doc.addEventListener(ev, blockEvent, true);
                  win.addEventListener(ev, blockEvent, true);
                }}
                for (const ev of ['blur', 'focusout']) {{
                  win.addEventListener(ev, blockEvent, true);
                }}

                // 拦截页面后续新绑定的切屏/失焦监听
                if (!win.__dshPatchedAEL && win.EventTarget && win.EventTarget.prototype.addEventListener) {{
                  win.__dshPatchedAEL = true;
                  const origAEL = win.EventTarget.prototype.addEventListener;
                  win.EventTarget.prototype.addEventListener = function(type, listener, options) {{
                    if (
                      win.__dshCourseSkipAutoResume &&
                      (type === 'visibilitychange' || type === 'webkitvisibilitychange' || (this === win && type === 'blur'))
                    ) {{
                      return;
                    }}
                    return origAEL.call(this, type, listener, options);
                  }};
                }}

                // 核心兜底：若页面在连接 CDP 之前已绑定最小化暂停逻辑，捕获 pause 事件并在 180ms 后自动拉起
                doc.addEventListener('pause', (e) => {{
                  try {{
                    if (!win.__dshCourseSkipAutoResume) return;
                    const v = e && e.target;
                    if (!v || v.tagName !== 'VIDEO') return;
                    if (v.ended || (Number.isFinite(v.duration) && v.duration > 0 && v.currentTime >= v.duration - 1.5)) return;
                    if (Date.now() - (win.__dshLastUserActTs || 0) < 600) return;
                    setTimeout(() => {{
                      try {{
                        if (!win.__dshCourseSkipAutoResume || !v.paused || v.ended) return;
                        if (Number.isFinite(v.duration) && v.duration > 0 && v.currentTime >= v.duration - 1.5) return;
                        // 若页面正弹出随堂选择题弹窗，不强行拉起播放，交由轮询引擎切入答题态
                        const hasPopupQuiz = Boolean(doc.querySelector('input[type="radio"]:not([disabled]), [role="dialog"] input[type="checkbox"]'));
                        if (hasPopupQuiz) return;
                        const p = v.play();
                        if (p && typeof p.catch === 'function') {{
                          p.catch(() => {{
                            v.muted = true;
                            v.play().catch(() => {{}});
                          }});
                        }}
                      }} catch (err) {{}}
                    }}, 180);
                  }} catch (err) {{}}
                }}, true);
              }}
              for (const f of Array.from(doc.querySelectorAll('iframe'))) {{
                try {{ if (f.contentWindow) installOnWindow(f.contentWindow); }} catch (e) {{}}
              }}
            }} catch (e) {{}}
          }};
          installOnWindow(window);
          return true;
        }})();
        """

    def enable_background_keepalive(self, active: bool = True) -> None:
        """在浏览器窗口最小化时保持页面聚焦、可见性状态与视频播放不被挂起（含同源 iframe 与跨页持久化）。"""
        self._keepalive_active = bool(active)
        try:
            self.send("Emulation.setFocusEmulationEnabled", {"enabled": self._keepalive_active})
        except Exception:
            pass
        js = self._build_keepalive_js(active=self._keepalive_active)
        if self._keepalive_active and not self._keepalive_script_registered:
            try:
                self.send("Page.addScriptToEvaluateOnNewDocument", {"source": js})
                self._keepalive_script_registered = True
            except Exception:
                pass
        try:
            self.evaluate(js)
        except Exception:
            pass

    def set_keepalive_active(self, active: bool) -> None:
        """动态开启/关闭自动防失焦拉起播放（暂停或停止刷课时设为 False，避免干扰用户手动暂停）。"""
        self._keepalive_active = bool(active)
        if self.ws is None:
            return
        self.enable_background_keepalive(active=self._keepalive_active)

    @staticmethod
    def _build_force_mute_js(enabled: bool = True) -> str:
        flag_js = "true" if enabled else "false"
        return f"""
        (() => {{
          const installMuteOnWindow = (win) => {{
            try {{
              if (!win || !win.document) return;
              const doc = win.document;
              win.__dshCourseSkipForceMute = {flag_js};

              // 递归收集所有 <video> / <audio>（穿透 Shadow DOM）
              const collectMedia = (root, out = []) => {{
                if (!root) return out;
                try {{
                  for (const el of Array.from(root.querySelectorAll('video, audio'))) {{
                    out.push(el);
                  }}
                  for (const host of Array.from(root.querySelectorAll('*'))) {{
                    if (host.shadowRoot) collectMedia(host.shadowRoot, out);
                  }}
                }} catch (e) {{}}
                return out;
              }};

              if (!win.__dshMutePatched && win.HTMLMediaElement && win.HTMLMediaElement.prototype) {{
                win.__dshMutePatched = true;
                const proto = win.HTMLMediaElement.prototype;
                const origMutedDesc = Object.getOwnPropertyDescriptor(proto, 'muted');
                const origVolDesc = Object.getOwnPropertyDescriptor(proto, 'volume');
                win.__dshOrigMutedSet = origMutedDesc && origMutedDesc.set;
                win.__dshOrigVolSet = origVolDesc && origVolDesc.set;

                if (origMutedDesc && origMutedDesc.set && origMutedDesc.configurable) {{
                  Object.defineProperty(proto, 'muted', {{
                    configurable: true,
                    enumerable: true,
                    get() {{
                      return origMutedDesc.get ? origMutedDesc.get.call(this) : true;
                    }},
                    set(val) {{
                      if (win.__dshCourseSkipForceMute) {{
                        origMutedDesc.set.call(this, true);
                      }} else {{
                        origMutedDesc.set.call(this, Boolean(val));
                      }}
                    }},
                  }});
                }}

                if (origVolDesc && origVolDesc.set && origVolDesc.configurable) {{
                  Object.defineProperty(proto, 'volume', {{
                    configurable: true,
                    enumerable: true,
                    get() {{
                      return origVolDesc.get ? origVolDesc.get.call(this) : 0;
                    }},
                    set(val) {{
                      if (win.__dshCourseSkipForceMute) {{
                        origVolDesc.set.call(this, 0);
                      }} else {{
                        origVolDesc.set.call(this, val);
                      }}
                    }},
                  }});
                }}

                // 拦截新建的 Web Audio API AudioContext，开启强制静音时直接挂起
                win.__dshAudioCtxs = [];
                for (const key of ['AudioContext', 'webkitAudioContext']) {{
                  const OrigAC = win[key];
                  if (typeof OrigAC === 'function' && !OrigAC.__dshWrapped) {{
                    const WrappedAC = function(...args) {{
                      const ctx = new OrigAC(...args);
                      try {{
                        win.__dshAudioCtxs.push(ctx);
                        if (win.__dshCourseSkipForceMute && typeof ctx.suspend === 'function') {{
                          ctx.suspend().catch(() => {{}});
                        }}
                      }} catch (e) {{}}
                      return ctx;
                    }};
                    WrappedAC.prototype = OrigAC.prototype;
                    WrappedAC.__dshWrapped = true;
                    try {{ win[key] = WrappedAC; }} catch (e) {{}}
                  }}
                }}

                const enforceOne = (el) => {{
                  if (!el || (el.tagName !== 'VIDEO' && el.tagName !== 'AUDIO')) return;
                  if (win.__dshCourseSkipForceMute) {{
                    try {{
                      if (win.__dshOrigMutedSet) win.__dshOrigMutedSet.call(el, true);
                      else el.muted = true;
                    }} catch (e) {{}}
                    try {{
                      if (win.__dshOrigVolSet) win.__dshOrigVolSet.call(el, 0);
                      else el.volume = 0;
                    }} catch (e) {{}}
                  }}
                }};
                for (const ev of ['volumechange', 'play', 'playing', 'loadedmetadata']) {{
                  doc.addEventListener(ev, (e) => {{
                    if (win.__dshCourseSkipForceMute) enforceOne(e && e.target);
                  }}, true);
                }}
              }}

              // 立即对当前文档内全部音视频元素和已捕获 AudioContext 执行切断/恢复
              const mediaList = collectMedia(doc);
              for (const el of mediaList) {{
                try {{
                  if (win.__dshCourseSkipForceMute) {{
                    if (el.__dshSavedVol === undefined && Number.isFinite(el.volume) && el.volume > 0) {{
                      el.__dshSavedVol = el.volume;
                    }}
                    if (win.__dshOrigMutedSet) win.__dshOrigMutedSet.call(el, true);
                    else el.muted = true;
                    if (win.__dshOrigVolSet) win.__dshOrigVolSet.call(el, 0);
                    else el.volume = 0;
                  }} else {{
                    if (win.__dshOrigMutedSet) win.__dshOrigMutedSet.call(el, false);
                    else el.muted = false;
                    const restoreVol = (typeof el.__dshSavedVol === 'number' && el.__dshSavedVol > 0) ? el.__dshSavedVol : 1;
                    if (win.__dshOrigVolSet) win.__dshOrigVolSet.call(el, restoreVol);
                    else el.volume = restoreVol;
                  }}
                }} catch (e) {{}}
              }}

              if (Array.isArray(win.__dshAudioCtxs)) {{
                for (const ctx of win.__dshAudioCtxs) {{
                  try {{
                    if (win.__dshCourseSkipForceMute && typeof ctx.suspend === 'function') {{
                      ctx.suspend().catch(() => {{}});
                    }} else if (!win.__dshCourseSkipForceMute && typeof ctx.resume === 'function') {{
                      ctx.resume().catch(() => {{}});
                    }}
                  }} catch (e) {{}}
                }}
              }}

              for (const f of Array.from(doc.querySelectorAll('iframe'))) {{
                try {{ if (f.contentWindow) installMuteOnWindow(f.contentWindow); }} catch (e) {{}}
              }}
            }} catch (e) {{}}
          }};
          installMuteOnWindow(window);
          return true;
        }})();
        """

    def set_force_mute(self, enabled: bool) -> bool:
        """
        彻底切断/恢复网页声音：
        1. 劫持 HTMLMediaElement.prototype.muted / volume 的 setter，防止播放器自动恢复音量；
        2. 穿透同源 iframe 与 Shadow DOM 强制所有 <video>/<audio> 为 muted=true 且 volume=0，并挂起 Web Audio；
        3. 注册 Page.addScriptToEvaluateOnNewDocument，切下一集/刷新页面时零延迟静音。
        """
        self._force_mute = bool(enabled)
        if self.ws is None:
            return False
        if self._mute_script_id:
            try:
                self.send("Page.removeScriptToEvaluateOnNewDocument", {"identifier": self._mute_script_id})
            except Exception:
                pass
            self._mute_script_id = None
        js = self._build_force_mute_js(enabled=self._force_mute)
        if self._force_mute:
            try:
                res = self.send("Page.addScriptToEvaluateOnNewDocument", {"source": js})
                self._mute_script_id = res.get("identifier")
            except Exception:
                pass
        try:
            return bool(self.evaluate(js))
        except Exception:
            return False

    def dispatch_mouse_click(self, x: float, y: float) -> bool:
        """通过 CDP Input.dispatchMouseEvent 发送受信任的鼠标点击。

        humanize 开启时模拟人手：从上一位置沿带随机抖动的贝塞尔曲线分步移动到目标，
        随机按压时长，而不是瞬移+固定 0ms 点击。"""
        try:
            cx, cy = float(x), float(y)
            if cx <= 0 or cy <= 0:
                return False
            if not self.humanize:
                self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": cx, "y": cy, "button": "none"})
                self.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": cx, "y": cy, "button": "left", "clickCount": 1})
                self.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": cx, "y": cy, "button": "left", "clickCount": 1})
                self._mouse_x, self._mouse_y = cx, cy
                return True
            sx, sy = self._mouse_x, self._mouse_y
            if sx is None or sy is None:
                # 首次点击：从目标附近一个随机起点出发
                sx = cx + random.uniform(-220.0, 220.0)
                sy = cy + random.uniform(-160.0, 160.0)
            steps = random.randint(9, 16)
            ctrl_x = (sx + cx) / 2.0 + random.uniform(-60.0, 60.0)
            ctrl_y = (sy + cy) / 2.0 + random.uniform(-45.0, 45.0)
            for i in range(1, steps + 1):
                t = i / float(steps)
                # 二次贝塞尔：sx,sy → ctrl → cx,cy，末步前叠加微抖
                px = (1 - t) ** 2 * sx + 2 * (1 - t) * t * ctrl_x + t ** 2 * cx
                py = (1 - t) ** 2 * sy + 2 * (1 - t) * t * ctrl_y + t ** 2 * cy
                if i < steps:
                    px += random.uniform(-2.5, 2.5)
                    py += random.uniform(-2.0, 2.0)
                self.send("Input.dispatchMouseEvent", {
                    "type": "mouseMoved", "x": round(px, 1), "y": round(py, 1), "button": "none",
                })
                time.sleep(random.uniform(0.008, 0.024))
            self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": cx, "y": cy, "button": "none"})
            time.sleep(random.uniform(0.05, 0.14))
            self.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": cx, "y": cy, "button": "left", "clickCount": 1})
            time.sleep(random.uniform(0.055, 0.13))
            self.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": cx, "y": cy, "button": "left", "clickCount": 1})
            self._mouse_x, self._mouse_y = cx, cy
            return True
        except Exception:
            return False

    def ensure_playing(self) -> bool:
        """当视频意外暂停或停滞时，主动尝试恢复播放（支持同源 iframe，含静音兜底与播放按钮点击）。"""
        js = r"""
        (() => {
          const collectDocs = (root, out = []) => {
            if (!root || out.includes(root)) return out;
            out.push(root);
            for (const f of Array.from(root.querySelectorAll('iframe'))) {
              try { if (f.contentDocument) collectDocs(f.contentDocument, out); } catch (e) {}
            }
            return out;
          };
          const docs = collectDocs(document);
          const videos = docs.flatMap(d => Array.from(d.querySelectorAll('video')));
          if (!videos.length) return false;
          const v = videos.sort((a, b) => (b.duration || 0) - (a.duration || 0))[0];
          if (v.ended || (Number.isFinite(v.duration) && v.duration > 0 && v.currentTime >= v.duration - 1)) {
            return false;
          }
          try {
            const p = v.play();
            if (p && typeof p.catch === 'function') {
              p.catch(() => {
                v.muted = true;
                v.play().catch(() => {});
              });
            }
          } catch (e) {}
          for (const d of docs) {
            const playBtn = d.querySelector(
              '.xt_video_player_play_btn, .vjs-play-control, .prism-play-btn, [class*="play-btn"], [aria-label*="播放"]'
            );
            if (playBtn && v.paused) {
              try { playBtn.click(); break; } catch (e) {}
            }
          }
          return true;
        })();
        """
        try:
            return bool(self.evaluate(js))
        except Exception:
            return False

    def set_playback_rate(self, rate: float = 1.0) -> bool:
        """设置网页视频播放倍速（范围 0.5x ~ 2.0x，默认 1.0x）。"""
        safe_rate = max(0.5, min(2.0, float(rate or 1.0)))
        if self.ws is None:
            return False
        js = f"""
        (() => {{
          const collectDocs = (root, out = []) => {{
            if (!root || out.includes(root)) return out;
            out.push(root);
            for (const f of Array.from(root.querySelectorAll('iframe'))) {{
              try {{ if (f.contentDocument) collectDocs(f.contentDocument, out); }} catch (e) {{}}
            }}
            return out;
          }};
          const docs = collectDocs(document);
          let count = 0;
          for (const d of docs) {{
            for (const v of Array.from(d.querySelectorAll('video'))) {{
              try {{
                if (Math.abs((v.playbackRate || 1) - {safe_rate}) > 0.01) {{
                  v.playbackRate = {safe_rate};
                }}
                count++;
              }} catch (e) {{}}
            }}
          }}
          return count > 0;
        }})();
        """
        try:
            return bool(self.evaluate(js))
        except Exception:
            return False

    def probe_state(self, auto_mute: bool = False, playback_rate: float = 1.0) -> Dict[str, Any]:
        """探测网页当前视频播放状态（支持同源 iframe、自动静音与可选倍速）、小节标题以及是否出现习题。"""
        mute_flag = "true" if auto_mute else "false"
        safe_rate = max(0.5, min(2.0, float(playback_rate or 1.0)))
        js = f"""
        (() => {{
          const autoMute = {mute_flag};
          const targetRate = {safe_rate};
          {_PAPER_KIT_JS}
          const collectDocs = (root, out = []) => {{
            if (!root || out.includes(root)) return out;
            out.push(root);
            for (const f of Array.from(root.querySelectorAll('iframe'))) {{
              try {{ if (f.contentDocument) collectDocs(f.contentDocument, out); }} catch (e) {{}}
            }}
            return out;
          }};
          const docs = collectDocs(document);
          const isElDisplayed = (el) => {{
            let cur = el;
            while (cur && cur.nodeType === 1) {{
              const win = (cur.ownerDocument && cur.ownerDocument.defaultView) || window;
              const st = win.getComputedStyle(cur);
              if (st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
              cur = cur.parentElement;
            }}
            return true;
          }};
          const isQuizOrExamUrl = /\\/(quiz|exam|homework|exercise|test|assessment)(\\/|\\?|$)/i.test(location.pathname + location.search);
          const videos = docs.flatMap(d => Array.from(d.querySelectorAll('video'))).filter(v => {{
            if (!isElDisplayed(v)) return false;
            const rect = v.getBoundingClientRect();
            if (rect.width > 50 && rect.height > 50) return true;
            // 仅在非测验/考试 URL 且页面疑似最小化（viewport 极小）时，才允许用 readyState 兜底
            if (!isQuizOrExamUrl && (window.innerWidth < 200 || window.innerHeight < 200)) {{
              return v.readyState > 0 || Boolean(v.currentSrc);
            }}
            return false;
          }});
          let videoInfo = null;
          let mainVideo = null;
          let mainNearEnd = false;
          if (videos.length > 0) {{
            if (autoMute) {{
              for (const d of docs) {{
                for (const m of Array.from(d.querySelectorAll('video, audio'))) {{
                  try {{
                    if (!m.muted) m.muted = true;
                    if (m.volume !== 0) m.volume = 0;
                  }} catch (e) {{}}
                }}
              }}
            }}
            const v = videos.sort((a, b) => (b.duration || 0) - (a.duration || 0))[0];
            mainVideo = v;
            if (Math.abs((v.playbackRate || 1) - targetRate) > 0.02) {{
              try {{ v.playbackRate = targetRate; }} catch (e) {{}}
            }}
            const duration = Number.isFinite(v.duration) ? v.duration : 0;
            const currentTime = Number.isFinite(v.currentTime) ? v.currentTime : 0;
            const actualRate = Math.max(0.5, Number(v.playbackRate) || 1);
            const nearEnd = duration > 0 && currentTime >= duration - 1.2;
            mainNearEnd = nearEnd;
            videoInfo = {{
              found: true,
              duration: duration,
              currentTime: currentTime,
              playbackRate: actualRate,
              remaining: Math.max(0, (duration - currentTime) / actualRate),
              paused: Boolean(v.paused),
              ended: Boolean(v.ended || nearEnd),
              src: v.currentSrc || v.src || '',
            }};
          }} else {{
            videoInfo = {{ found: false, duration: 0, currentTime: 0, playbackRate: 1.0, remaining: 0, paused: false, ended: false, src: '' }};
          }}

          const isVisible = (el) => {{
            if (!el || !isElDisplayed(el)) return false;
            const r = el.getBoundingClientRect();
            return r.width > 4 && r.height > 4;
          }};

          // 精准提取当前小节标题（过滤“目录/讨论区”等通用导航词）
          let unitTitle = '';
          const ignoreTitles = new Set(['目录', '讨论区', '课程', '学习空间', '详情']);
          const headingNodes = Array.from(document.querySelectorAll(
            '.title-fl, .leaf-title, .course-title, [class*="header"] h1, [class*="header"] h2, main h1, main h2'
          ));
          for (const h of headingNodes) {{
            if (!isVisible(h)) continue;
            const t = (h.innerText || '').trim().split('\\n')[0].trim();
            if (t && t.length >= 2 && t.length <= 80 && !ignoreTitles.has(t)) {{
              unitTitle = t;
              break;
            }}
          }}

          // 跨同源 iframe 排除讲稿/知识导引/讨论区/左侧目录导航区，杜绝把目录树文字误判为当前页题目或录音按钮
          const isDiscussionOrGuide = (el) => {{
            const tag = (el.tagName || '').toLowerCase();
            if (tag === 'aside' || tag === 'nav') return true;
            const cls = (typeof el.className === 'string' ? el.className : ((el.getAttribute && el.getAttribute('class')) || '')).toLowerCase();
            if (/comment|discuss|guide|transcript|caption|subtitle|outline|catalog|sidebar|menu|chapter-list|unit-list|tree/.test(cls)) return true;
            return false;
          }};
          const isInExcludedZone = (el) => {{
            let p = el;
            while (p && p !== (el.ownerDocument && el.ownerDocument.body)) {{
              if (isDiscussionOrGuide(p)) return true;
              p = p.parentElement;
            }}
            return false;
          }};

          // 过滤出未禁用、未只读、且不在导航/讨论区的真实可作答单选/复选框（兼容 ElementUI/雨课堂/U校园自定义选项组件）
          const allVisibleInputs = docs.flatMap(d => Array.from(d.querySelectorAll(
            'input[type="radio"], input[type="checkbox"], [role="radio"], [role="checkbox"], .el-radio, .el-checkbox'
          ))).filter(el => {{
            return isVisible(el) && !isInExcludedZone(el);
          }});
          const inputs = allVisibleInputs.filter(el => {{
            if (el.disabled || el.readOnly || el.getAttribute('aria-disabled') === 'true') return false;
            const cls = (typeof el.className === 'string' ? el.className : ((el.getAttribute && el.getAttribute('class')) || '')).toLowerCase();
            if (/is-disabled|disabled/.test(cls)) return false;
            const innerInp = el.querySelector && el.querySelector('input[type="radio"], input[type="checkbox"]');
            if (innerInp && (innerInp.disabled || innerInp.readOnly)) return false;
            return true;
          }});
          const videoPlaying = Boolean(videoInfo && videoInfo.found && !videoInfo.paused && !videoInfo.ended);

          // 最高优先级：检测安全核验 / 人机验证码弹窗（穿透同源 iframe、Shadow DOM 以及跨域验证码 iframe）
          // 严格区分高确定性弹窗提示词与宽泛术语，避免把网络安全课程正文里的“安全验证/人机验证”误判为弹窗
          let securityCheck = {{ detected: false, reason: '' }};
          {{
            const strictSecPattern = /(请完成安全核验|请完成安全验证|按住[“"']?起[”"']?点|请从[“"']?起[”"']?点开始|向右滑动完成|滑动拼图|拖动滑块|点击完成验证|verify\\s+you\\s+are\\s+human|security\\s+verification)/i;
            const looseSecPattern = /(安全核验|安全验证|人机验证|行为验证|图形验证码)/i;
            const isOverlayLike = (el) => {{
              let cur = el;
              for (let d = 0; cur && cur.nodeType === 1 && d < 8; d++) {{
                const role = String(cur.getAttribute && cur.getAttribute('role') || '').toLowerCase();
                const cls = (typeof cur.className === 'string' ? cur.className : ((cur.getAttribute && cur.getAttribute('class')) || '')).toLowerCase();
                const idStr = String(cur.id || '').toLowerCase();
                if (role === 'dialog' || role === 'alertdialog') return true;
                if (/(modal|dialog|popup|captcha|geetest|nc_wrapper|tcaptcha|security-verify|security-check|verify-box|verify-mask)/.test(cls + ' ' + idStr)) return true;
                try {{
                  const win = (cur.ownerDocument && cur.ownerDocument.defaultView) || window;
                  const st = win.getComputedStyle(cur);
                  if ((st.position === 'fixed' || st.position === 'absolute') && (Number(st.zIndex) || 0) >= 100) return true;
                }} catch (e) {{}}
                cur = cur.parentElement;
              }}
              return false;
            }};
            const secRoots = [...docs];
            for (const d of docs) {{
              try {{
                for (const host of Array.from(d.querySelectorAll('*'))) {{
                  if (host.shadowRoot) secRoots.push(host.shadowRoot);
                }}
              }} catch (e) {{}}
            }}
            const secNodes = secRoots.flatMap(r => Array.from(r.querySelectorAll(
              '[role="dialog"], [class*="modal"], [class*="dialog"], [class*="popup"], [class*="captcha"], [class*="verify"], [class*="security"], [class*="geetest"], [class*="nc_wrapper"], [class*="tcaptcha"], [id*="captcha"], h1, h2, h3, h4, p, div'
            ))).filter(el => {{
              if (!isVisible(el) || isInExcludedZone(el)) return false;
              const cls = (typeof el.className === 'string' ? el.className : ((el.getAttribute && el.getAttribute('class')) || '')).toLowerCase();
              const idStr = String(el.id || '').toLowerCase();
              const txt = (el.innerText || '').trim().replace(/\\s+/g, ' ');
              if (txt.length >= 4 && txt.length <= 260) {{
                if (strictSecPattern.test(txt)) return true;
                if (looseSecPattern.test(txt) && isOverlayLike(el)) return true;
              }}
              const rect = el.getBoundingClientRect();
              if (rect.width >= 160 && rect.height >= 80 && /(captcha|geetest|nc_wrapper|tcaptcha|security-verify|security-check)/.test(cls + ' ' + idStr)) {{
                return true;
              }}
              return false;
            }});
            // 跨域验证码 iframe 兜底（无法读 contentDocument，但可检查 iframe 自身的 src/id/class/尺寸）
            const secIframe = docs.flatMap(d => Array.from(d.querySelectorAll('iframe'))).find(f => {{
              if (!isVisible(f)) return false;
              const rect = f.getBoundingClientRect();
              if (rect.width < 180 || rect.height < 120) return false;
              const meta = (
                String(f.src || '') + ' ' + String(f.id || '') + ' ' + String(f.title || '') + ' ' +
                (typeof f.className === 'string' ? f.className : '')
              ).toLowerCase();
              return /(captcha|tcaptcha|geetest|yidun|dun\\.163|aliyun.*verify|security|verifycode|waf|challenge)/.test(meta);
            }});
            if (secNodes.length > 0 || secIframe) {{
              let bestTxt = '检测到安全核验 / 人机验证弹窗';
              if (secNodes.length > 0) {{
                secNodes.sort((a, b) => ((a.innerText || '').trim().length || 999) - ((b.innerText || '').trim().length || 999));
                bestTxt = (secNodes[0].innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 80) || bestTxt;
              }} else if (secIframe) {{
                bestTxt = '检测到跨域安全核验 / 人机验证弹窗（iframe）';
              }}
              securityCheck = {{
                detected: true,
                reason: bestTxt,
              }};
              if (videoInfo) {{
                videoInfo.found = false;
                videoInfo.duration = 0;
                videoInfo.remaining = 0;
              }}
            }}
          }}

          // 优先检测考试/测验/作业入口封面页（先于 quizContainers，防止入口页外层 .exam/.quiz 容器抢跑误判为正在做题）
          let quizEntry = {{ detected: false, is_timed_exam: false, button_text: '' }};
          if (!securityCheck.detected && !videoPlaying && inputs.length === 0) {{
            const entryBtnPattern = /^(开始答题|继续答题|开始考试|开始测验|进入答题|进入测验|进入作业|开始作答|Start\\s*(Quiz|Exam|Test))$/i;
            // 雨课堂等平台的答题入口常渲染在同源 iframe 内，且按钮是 div.btn-quiz / span 而非 <button>，
            // 因此这里跨同源 iframe 收集文本并放宽候选节点选择器（只按精确文案匹配，避免误认正文）。
            const entryBtn = docs
              .flatMap(d => Array.from(d.querySelectorAll('button, a, [role="button"], .el-button, [class*="btn"], [class*="button"], div, span')))
              .find(el => {{
                if (!isVisible(el) || isInExcludedZone(el)) return false;
                const t = (el.innerText || '').trim().replace(/\\s+/g, '');
                return t.length >= 2 && t.length <= 20 && entryBtnPattern.test(t);
              }});
            const pageTxt = docs.map(d => ((d.body && d.body.innerText) || '').slice(0, 1800)).join('\\n').slice(0, 6000);
            const hasExamMeta = /(考生须知|考试限时|试卷分数|考试时间|答题限时)/.test(pageTxt);
            // 点击入口后部分平台会在新标签打开独立的考试系统，先弹出“考试限时…点击开始后计时”的确认框，
            // 主按钮文案只有一个“开始”。仅在同时出现计时/自动交卷提示时才认作确认闸门，避免误点视频控件。
            const confirmGateCtx = /(开始计时后[^。\\n]{0,20}(退出|继续)|计时仍会继续|考试时长用尽|自动提交你的试卷|点击[“"「]?开始[”"」]?后开始计时)/.test(pageTxt);
            const confirmBtn = confirmGateCtx
              ? docs
                  .flatMap(d => Array.from(d.querySelectorAll('button, a, [role="button"], .el-button, [class*="btn"], [class*="button"], span, div')))
                  .find(el => {{
                    if (!isVisible(el) || isInExcludedZone(el)) return false;
                    const t = (el.innerText || '').trim().replace(/\\s+/g, '');
                    return /^(开始|立即开始|开始考试|确认开始)$/.test(t);
                  }})
              : null;
            if (confirmBtn) {{
              quizEntry = {{
                detected: true,
                is_timed_exam: true,
                is_confirm_gate: true,
                button_text: (confirmBtn.innerText || '').trim().slice(0, 20),
              }};
              if (videoInfo) {{
                videoInfo.found = false;
                videoInfo.duration = 0;
                videoInfo.remaining = 0;
              }}
            }} else if (entryBtn || (isQuizOrExamUrl && hasExamMeta)) {{
              quizEntry = {{
                detected: true,
                is_timed_exam: Boolean(hasExamMeta || /考试/.test(unitTitle || '')),
                button_text: entryBtn ? (entryBtn.innerText || '').trim().slice(0, 20) : '',
              }};
              if (videoInfo) {{
                videoInfo.found = false;
                videoInfo.duration = 0;
                videoInfo.remaining = 0;
              }}
            }}
          }}

          // 检测已完成/已交卷的只读回顾页（所有选项被禁用或无可用提交按钮，且显示已完成/已批改/我的答案/正确答案/提交成功），避免反复推送旧题
          let completedReadonly = {{ detected: false, reason: '' }};
          if (!securityCheck.detected && !videoInfo.found && !quizEntry.detected) {{
            const editableTextBoxes = docs
              .flatMap(d => Array.from(d.querySelectorAll('textarea, input[type="text"], input:not([type])')))
              .filter(el => isVisible(el) && !isInExcludedZone(el) && !el.disabled && !el.readOnly && !/(搜索|查找|观点|评论)/.test(String(el.placeholder || '')));
            const activeSubmitBtn = docs
              .flatMap(d => Array.from(d.querySelectorAll('button, input[type="submit"], [role="button"]')))
              .find(el => {{
                if (!isVisible(el) || isInExcludedZone(el) || el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
                const cls = (typeof el.className === 'string' ? el.className : ((el.getAttribute && el.getAttribute('class')) || '')).toLowerCase();
                if (/is-disabled|disabled/.test(cls)) return false;
                const t = (el.innerText || el.value || '').trim();
                return t.length <= 16 && /^(提交|提交答案|交卷|核对答案|确认提交|Submit|Check)$/i.test(t);
              }});
            const hasRedoBtn = docs
              .flatMap(d => Array.from(d.querySelectorAll('button, a, [role="button"], span')))
              .some(el => {{
                if (!isVisible(el) || isInExcludedZone(el)) return false;
                const t = (el.innerText || '').trim();
                return t.length <= 16 && /(再做一次|重做|重新作答|Try\\s*Again|Redo)/i.test(t);
              }});
            const mainText = docs.map(d => {{
              if (!d.body) return '';
              const parts = [];
              for (const ch of Array.from(d.body.children || [])) {{
                if (!isInExcludedZone(ch)) parts.push(ch.innerText || '');
              }}
              const joined = parts.join('\\n').trim();
              return (joined || d.body.innerText || '').slice(0, 2200);
            }}).join('\\n');
            const anySubmitBtn = Boolean(docs
              .flatMap(d => Array.from(d.querySelectorAll('button, input[type="submit"], [role="button"]')))
              .find(el => {{
                if (!isVisible(el) || isInExcludedZone(el)) return false;
                const t = (el.innerText || el.value || '').trim();
                return t.length <= 16 && /^(提交|提交答案|交卷|核对答案|确认提交|Submit|Check)$/i.test(t);
              }}));
            const hasDoneHint = /(已完成|已提交|已批改|已交卷|提交成功|查看解析|答案解析|我的答案|正确答案|我的成绩|最终成绩|本次得分|本题得分)/.test(mainText);
            const hasStrictSubmitDone = /(已提交|提交成功|已交卷|我的答案|正确答案|本题得分|本次得分)/.test(mainText);
            if (
              !activeSubmitBtn
              && !hasRedoBtn
              && editableTextBoxes.length === 0
              && (
                (inputs.length === 0 && !anySubmitBtn && (allVisibleInputs.length >= 2 || (isQuizOrExamUrl && hasDoneHint)))
                || (inputs.length > 0 && hasStrictSubmitDone)
              )
            ) {{
              completedReadonly = {{ detected: true, reason: '已提交/已完成的只读习题回顾页' }};
            }}
          }}

          const quizContainers = (securityCheck.detected || quizEntry.detected || completedReadonly.detected)
            ? []
            : docs.flatMap(d => Array.from(d.querySelectorAll(
                '.quiz, .question, .exam, .subject-item, .problem-item, .exercise-item, .topic-item, [class*="quiz"], [class*="Question"], [class*="TiMu"], [class*="subject"], [class*="problem"], [class*="exercise"], [class*="homework"], [role="dialog"], [class*="modal"], [class*="popup"]'
              ))).filter(el => {{
                if (!isVisible(el) || isInExcludedZone(el)) return false;
                const hasOptionInput = Boolean(Array.from(el.querySelectorAll(
                  'input[type="radio"], input[type="checkbox"], [role="radio"], [role="checkbox"], .el-radio, .el-checkbox, [class*="option-item"]'
                )).some(i => isVisible(i) && !i.disabled && !/disabled/i.test(String(i.className || ''))));
                if (videoPlaying && !hasOptionInput) {{
                  const btnTxt = Array.from(el.querySelectorAll('button, [role="button"]')).map(b => (b.innerText || '').trim()).join(' ');
                  if (!/(提交|作答|确定|继续播放)/.test(btnTxt)) return false;
                }}
                const txt = (el.innerText || '').trim();
                return txt.length >= 8 && (hasOptionInput || /[A-D][\\.、]\\s*\\S/.test(txt));
              }});

          let quiz = null;
          if (!securityCheck.detected && !quizEntry.detected && !completedReadonly.detected && (inputs.length >= 2 || quizContainers.length > 0)) {{
            let paperInfo = null;
            try {{ paperInfo = __csPaperKit.paper(); }} catch (e) {{ paperInfo = null; }}
            if (paperInfo && paperInfo.is_paper) {{
              const firstQ = paperInfo.questions[0] || {{ options: [] }};
              quiz = {{
                detected: true,
                paper: paperInfo,
                text_preview: paperInfo.questions.map(q => q.stem).join('\\n').slice(0, 1200),
                option_count: paperInfo.questions.reduce((n, q) => n + q.options.length, 0),
                options: firstQ.options.slice(0, 12).map(o => (o.label + ' ' + o.text).trim()),
                has_visual_media: paperInfo.questions.some(q => q.has_visual_media),
              }};
            }} else {{
            const leafContainers = quizContainers.filter(el => !quizContainers.some(other => other !== el && el.contains(other)));
            const bestContainer = (leafContainers.length ? leafContainers : quizContainers)
              .slice()
              .sort((a, b) => ((a.innerText || '').trim().length || 99999) - ((b.innerText || '').trim().length || 99999))[0];
            const root = bestContainer || (inputs[0] && inputs[0].ownerDocument.body) || document.body;
            const options = [];
            const labels = Array.from(root.querySelectorAll('label, li, .option, [class*="option"], [class*="Option"]')).filter(el => isVisible(el) && !isInExcludedZone(el));
            for (const lb of labels.slice(0, 12)) {{
              const t = (lb.innerText || '').trim().replace(/\\s+/g, ' ');
              if (t && t.length <= 200) options.push(t);
            }}
            const hasVisualMedia = Array.from(root.querySelectorAll('img, canvas, math, .katex, .MathJax, svg')).some(el => {{
              if (!isVisible(el)) return false;
              const tag = (el.tagName || '').toLowerCase();
              const r = el.getBoundingClientRect();
              if (tag === 'svg') return r.width > 64 || r.height > 64;
              if (tag === 'img' || tag === 'canvas') return r.width > 36 && r.height > 24;
              return true;
            }});
            const quizText = (root.innerText || '').trim().slice(0, 1200);
            quiz = {{
              detected: true,
              text_preview: quizText,
              option_count: inputs.length || options.length,
              options: options.slice(0, 10),
              has_visual_media: hasVisualMedia,
            }};
            }}
          }} else {{
            quiz = {{ detected: false }};
          }}

          // 仅在确认无安全核验、未弹出习题、非入口页且非只读回顾页时，才自动拉起意外暂停的视频
          if (!securityCheck.detected && !quiz.detected && !quizEntry.detected && !completedReadonly.detected && mainVideo && mainVideo.paused && !mainVideo.ended && !mainNearEnd && videoInfo.duration > 0) {{
            try {{
              const p = mainVideo.play();
              if (p && typeof p.catch === 'function') {{
                p.catch(() => {{
                  mainVideo.muted = true;
                  mainVideo.play().catch(() => {{}});
                }});
              }}
            }} catch (e) {{}}
          }}

          // 检测需要语音输入/口语录音评测的任务页（严格排除左侧目录/导航/讨论区/播放器控件）
          let speechTask = {{ detected: false, reason: '' }};
          if (!securityCheck.detected && !videoPlaying && !quizEntry.detected && !completedReadonly.detected) {{
            const speechBtnPattern = /(开始录音|点击录音|重新录音|停止录音|按住说话|语音输入|语音评测|口语评测|口语练习|开始跟读|点击跟读|开始朗读|录制音频|Start\\s*Recording|Click\\s*to\\s*Record|Hold\\s*to\\s*Speak)/i;
            const speechCandidates = docs.flatMap(d => Array.from(d.querySelectorAll(
              'button, [role="button"], a, span, div, [class*="record"], [class*="mic"], [class*="speech"], [class*="oral"], [class*="speaking"]'
            ))).filter(el => {{
              if (!isVisible(el) || isInExcludedZone(el)) return false;
              if (el.closest && el.closest('video, .vjs-control-bar, [class*="video-control"], [class*="player-control"]')) return false;
              const cls = (typeof el.className === 'string' ? el.className : ((el.getAttribute && el.getAttribute('class')) || '')).toLowerCase();
              if (/mute|volume|audio-play|listen/.test(cls)) return false;
              const txt = ((el.innerText || '') + ' ' + (el.title || '') + ' ' + (el.getAttribute('aria-label') || '')).trim();
              if (txt.length <= 60 && speechBtnPattern.test(txt)) return true;
              const rect = el.getBoundingClientRect();
              if (rect.width >= 24 && rect.width <= 180 && rect.height >= 24 && rect.height <= 180) {{
                if (/(record-btn|btn-record|mic-btn|microphone|voice-input|speech-record|oral-record)/.test(cls)) return true;
              }}
              return false;
            }});
            if (speechCandidates.length > 0) {{
              const first = speechCandidates[0];
              const reasonTxt = ((first.innerText || '') + ' ' + (first.title || '') + ' ' + (first.getAttribute('aria-label') || '')).trim().replace(/\\s+/g, ' ').slice(0, 40)
                || '检测到录音/麦克风输入控件';
              speechTask = {{ detected: true, reason: reasonTxt }};
            }}
          }}

          // 检测当前小节本身是否已在主内容区顶部明确标为“已完成”（如雨课堂右上角“已完成 详情 < >”）
          let unitCompleted = false;
          const statusBadges = Array.from(document.querySelectorAll('span, div, button, p')).filter(el => {{
            if (!isVisible(el) || isInExcludedZone(el)) return false;
            const r = el.getBoundingClientRect();
            if (r.top > 240 || r.left < 240 || r.width > 160 || r.height > 48) return false;
            const t = (el.innerText || '').trim();
            return /^(已完成|已学习|已看完|完成度[：:\\s]*100%)$/.test(t);
          }});
          if (statusBadges.length > 0) {{
            unitCompleted = true;
          }}

          let hasUnfinishedHint = false;
          const bodyHeadText = (document.body && document.body.innerText ? document.body.innerText.slice(0, 1200) : '');
          const pctMatch = bodyHeadText.match(/完成度[：:\\s]*(\\d+(?:\\.\\d+)?)%/);
          if (pctMatch && Number(pctMatch[1]) < 99.9) {{
            hasUnfinishedHint = true;
          }}

          return {{
            title: unitTitle || document.title || '',
            url: location.href || '',
            video: videoInfo,
            security_check: securityCheck,
            quiz: quiz,
            quiz_entry: quizEntry,
            completed_readonly: completedReadonly,
            speech_task: speechTask,
            unit_completed: unitCompleted,
            has_unfinished_hint: hasUnfinishedHint,
          }};
        }})();
        """
        return self.evaluate(js) or {}

    def click_quiz_entry(self, button_text: str = "", dry_run: bool = False) -> Dict[str, Any]:
        """点击答题/考试入口封面页上的【开始答题 / 继续答题 / 进入测验】等按钮。

        支持同源 iframe（雨课堂的入口封面位于 iframe-quiz 中）以及 div/span 伪装按钮。
        默认先触发 DOM click 让 Vue/React 处理器响应，并返回视口绝对坐标供调用方在无跳转时用真实鼠标兜底。
        """
        want_json = json.dumps(str(button_text or "").strip(), ensure_ascii=False)
        dry_flag = "true" if dry_run else "false"
        js = f"""
        (async () => {{
          const wantText = {want_json};
          const dryRun = {dry_flag};
          const collectDocs = (root, out = []) => {{
            if (!root || out.includes(root)) return out;
            out.push(root);
            for (const f of Array.from(root.querySelectorAll('iframe'))) {{
              try {{ if (f.contentDocument) collectDocs(f.contentDocument, out); }} catch (e) {{}}
            }}
            return out;
          }};
          const docs = collectDocs(document);
          const isVisible = (el) => {{
            if (!el) return false;
            let cur = el;
            while (cur && cur.nodeType === 1) {{
              const win = (cur.ownerDocument && cur.ownerDocument.defaultView) || window;
              const st = win.getComputedStyle(cur);
              if (st.display === 'none' || st.visibility === 'hidden' || Number(st.opacity) === 0) return false;
              cur = cur.parentElement;
            }}
            const r = el.getBoundingClientRect();
            return r.width > 4 && r.height > 4;
          }};
          const isInExcludedZone = (el) => {{
            const bad = /comment|discuss|guide|transcript|caption|subtitle|outline|catalog|sidebar|menu|chapter-list|unit-list|tree/i;
            let p = el;
            while (p && p !== (el.ownerDocument && el.ownerDocument.body)) {{
              const tag = (p.tagName || '').toLowerCase();
              if (tag === 'aside' || tag === 'nav') return true;
              const cls = (typeof p.className === 'string' ? p.className : ((p.getAttribute && p.getAttribute('class')) || ''));
              if (bad.test(cls)) return true;
              p = p.parentElement;
            }}
            return false;
          }};
          const entryPattern = /^(开始答题|继续答题|开始考试|开始测验|进入答题|进入测验|进入作业|开始作答|继续作答|重新答题|Start\\s*(Quiz|Exam|Test))$/i;
          const norm = (s) => String(s || '').replace(/\\s+/g, '').trim();
          const wanted = norm(wantText);
          const nodes = docs.flatMap(d => Array.from(d.querySelectorAll('button, a, [role="button"], .el-button, [class*="btn"], [class*="button"], div, span, p')));
          const seen = new Set();
          const cands = [];
          for (const el of nodes) {{
            if (seen.has(el)) continue;
            seen.add(el);
            if (!isVisible(el) || isInExcludedZone(el)) continue;
            if (el.closest && el.closest('video, .vjs-control-bar, [class*="video-control"], [class*="player-control"]')) continue;
            const t = norm(el.innerText);
            if (t.length < 2 || t.length > 24) continue;
            const matched = wanted ? (t === wanted || (entryPattern.test(t) && t.includes(wanted))) : entryPattern.test(t);
            if (!matched) continue;
            const r = el.getBoundingClientRect();
            // 取最内层最小节点（如 span.linkkk / div.btn-quiz），点击会冒泡到挂载监听器的父节点
            cands.push({{ el, text: t, area: r.width * r.height, w: r.width, h: r.height }});
          }}
          if (!cands.length) {{
            return {{ found: false, clicked: false, reason: '未找到可点击的答题入口按钮', label: wantText || '' }};
          }}
          cands.sort((a, b) => a.area - b.area);
          const best = cands[0];
          const el = best.el;
          const rect = el.getBoundingClientRect();
          // 换算成顶层视口坐标，供 CDP Input.dispatchMouseEvent 真实鼠标点击兜底
          let absLeft = rect.left;
          let absTop = rect.top;
          let win = el.ownerDocument && el.ownerDocument.defaultView;
          let depth = 0;
          while (win && win.frameElement && depth < 8) {{
            const fr = win.frameElement.getBoundingClientRect();
            absLeft += fr.left;
            absTop += fr.top;
            win = win.frameElement.ownerDocument && win.frameElement.ownerDocument.defaultView;
            depth++;
          }}
          const rectInfo = {{
            x: Math.round(absLeft + rect.width / 2),
            y: Math.round(absTop + rect.height / 2),
            left: Math.round(absLeft),
            top: Math.round(absTop),
            width: Math.round(rect.width),
            height: Math.round(rect.height),
          }};
          if (dryRun) {{
            return {{ found: true, clicked: false, dry_run: true, label: best.text, tag: el.tagName, cls: (typeof el.className === 'string' ? el.className : '').slice(0, 60), rect: rectInfo }};
          }}
          try {{ el.scrollIntoView({{ block: 'center', inline: 'center' }}); }} catch (e) {{}}
          // 等滚动稳定后重新取坐标：用 CDP Input.dispatchMouseEvent 发受信任的真实鼠标点击，
          // 很多考试系统只认 isTrusted 事件，DOM el.click() 只会滚动、不会开始考试。
          await new Promise(r => setTimeout(r, 350));
          const rect2 = el.getBoundingClientRect();
          let absLeft2 = rect2.left;
          let absTop2 = rect2.top;
          let win2 = el.ownerDocument && el.ownerDocument.defaultView;
          let depth2 = 0;
          while (win2 && win2.frameElement && depth2 < 8) {{
            const fr2 = win2.frameElement.getBoundingClientRect();
            absLeft2 += fr2.left;
            absTop2 += fr2.top;
            win2 = win2.frameElement.ownerDocument && win2.frameElement.ownerDocument.defaultView;
            depth2++;
          }}
          const rectInfo2 = {{
            x: Math.round(absLeft2 + rect2.width / 2),
            y: Math.round(absTop2 + rect2.height / 2),
            left: Math.round(absLeft2),
            top: Math.round(absTop2),
            width: Math.round(rect2.width),
            height: Math.round(rect2.height),
          }};
          return {{
            found: true,
            clicked: false,
            label: best.text,
            tag: el.tagName,
            cls: (typeof el.className === 'string' ? el.className : '').slice(0, 60),
            rect: rectInfo2,
            href: location.href,
          }};
        }})();
        """
        res = self.evaluate(js, await_promise=True) or {"found": False, "clicked": False, "reason": "入口按钮点击脚本未返回结果"}
        if dry_run or not isinstance(res, dict) or not res.get("found"):
            return res
        rect = res.get("rect") or {}
        x, y = rect.get("x"), rect.get("y")
        trust_clicked = False
        if x and y:
            trust_clicked = self.dispatch_mouse_click(x, y)
        res["dom_clicked"] = False
        res["clicked"] = bool(trust_clicked)
        res["click_method"] = "cdp-mouse" if trust_clicked else "none"
        res["rect"] = rect
        if trust_clicked:
            time.sleep(1.4)
        return res

    def capture_screenshot(self, out_path: str) -> Dict[str, Any]:
        """通过 CDP 后台抓取当前标签页画面（严禁调用 Page.bringToFront 以免把最小化窗口强行弹到桌面），自动压缩为 <=1280px JPEG。"""
        params = {"format": "jpeg", "quality": 78, "fromSurface": True, "optimizeForSpeed": True}
        try:
            res = self.send("Page.captureScreenshot", params)
        except Exception:
            # 不调用 Page.bringToFront（会强制还原最小化窗口抢焦点），仅尝试静默降级 fromSurface=False 一次
            res = self.send("Page.captureScreenshot", {"format": "jpeg", "quality": 78, "fromSurface": False, "optimizeForSpeed": True})
        b64 = res.get("data", "")
        if not b64:
            raise RuntimeError("CDP Page.captureScreenshot 未返回图像数据")
        raw = base64.b64decode(b64)
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        width, height = 0, 0
        try:
            import io
            from PIL import Image

            with Image.open(io.BytesIO(raw)) as im:
                im = im.convert("RGB")
                max_side = 1280
                if max(im.size) > max_side:
                    im.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
                width, height = im.size
                im.save(out_path, format="JPEG", quality=78, optimize=True)
        except Exception:
            with open(out_path, "wb") as f:
                f.write(raw)
        return {
            "path": out_path,
            "width": width,
            "height": height,
            "was_minimized": False,
        }

    def click_next_video(self, custom_selector: str = "", skip_strategies: Optional[List[str]] = None) -> Dict[str, Any]:
        """
        智能切换下一集（按优先级依次尝试 5 种策略，支持雨课堂/超星/智慧树跨章节目录，并支持按策略名跳过已试无效策略）：
        1. 用户自定义 CSS 选择器；
        2. 顶部/右侧明确“下一节 / `>` 翻页箭头”按钮；
        3. 雨课堂右上角成对 `< >` 翻页图标按钮（支持 div/button/span/i/svg/a）；
        4. 左侧课程目录树扁平遍历（支持 class/背景色含父级/当前标题文本匹配四重定位，完美跨章节）；
        5. 通用文字关键词按钮 + 仅限目录容器内的 active 下一兄弟兜底。
        """
        sel_json = json.dumps(custom_selector or "")
        skip_json = json.dumps(list(skip_strategies or []))
        js = f"""
        (() => {{
          const customSel = {sel_json};
          const skipSet = new Set({skip_json});
          const shouldSkip = (name) => skipSet.has(name);
          const isVisible = (el) => {{
            if (!el) return false;
            const style = window.getComputedStyle(el);
            if (style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity) === 0) return false;
            const r = el.getBoundingClientRect();
            return r.width > 4 && r.height > 4;
          }};
          const getCls = (el) => (typeof el.className === 'string' ? el.className : ((el.getAttribute && el.getAttribute('class')) || ''));
          const isDisabled = (el) => {{
            if (!el) return true;
            if (el.disabled || el.getAttribute('aria-disabled') === 'true') return true;
            const cls = getCls(el);
            return /disabled|is-disabled|ban/i.test(cls);
          }};
          const videoRects = Array.from(document.querySelectorAll('video')).map(v => v.getBoundingClientRect()).filter(r => r.width > 80 && r.height > 80);
          const isInsidePlayer = (el) => {{
            if (!el) return false;
            if (el.closest && el.closest('.vjs-control-bar, .xt_video_player_controls, .prism-controlbar, .dplayer-controller, [class*="control-bar"], [class*="controlbar"], [class*="video-control"]')) {{
              return true;
            }}
            const r = el.getBoundingClientRect();
            const cx = r.left + r.width / 2;
            const cy = r.top + r.height / 2;
            return videoRects.some(vr => cx >= vr.left && cx <= vr.right && cy >= vr.top && cy <= vr.bottom);
          }};
          const resolveClickable = (el) => {{
            if (!el) return null;
            if (el.namespaceURI === 'http://www.w3.org/2000/svg') {{
              return el.closest('button, a, [role="button"], span, div, li') || el;
            }}
            return el;
          }};
          const tryClick = (rawEl, via) => {{
            const el = resolveClickable(rawEl);
            if (!isVisible(el) || isDisabled(el)) return null;
            // 防止 <a target="_blank"> 或 JS window.open() 在切集时弹出多余新标签页，强制在当前页内跳转
            const anchor = el.tagName === 'A' ? el : (el.closest ? el.closest('a') : null);
            if (anchor && String(anchor.getAttribute('target') || '').toLowerCase() === '_blank') {{
              try {{ anchor.setAttribute('target', '_self'); }} catch (e) {{}}
            }}
            if (!window.__dshOrigWindowOpen) {{
              window.__dshOrigWindowOpen = window.open;
              try {{
                window.open = function(u, ...rest) {{
                  if (Date.now() < (window.__dshRedirectOpenUntil || 0)) {{
                    if (typeof u === 'string' && u.trim() && !u.startsWith('javascript:')) {{
                      location.href = u;
                      return window;
                    }}
                  }}
                  return window.__dshOrigWindowOpen.call(window, u, ...rest);
                }};
              }} catch (e) {{}}
            }}
            window.__dshRedirectOpenUntil = Date.now() + 3500;
            try {{ el.scrollIntoView({{ block: 'center', inline: 'center' }}); }} catch (e) {{}}
            const r = el.getBoundingClientRect();
            const cx = Math.round(r.left + r.width / 2);
            const cy = Math.round(r.top + r.height / 2);
            try {{
              const opts = {{ bubbles: true, cancelable: true, view: window, clientX: cx, clientY: cy }};
              el.dispatchEvent(new MouseEvent('mousedown', opts));
              el.dispatchEvent(new MouseEvent('mouseup', opts));
              if (typeof el.click === 'function') {{
                el.click();
              }} else {{
                el.dispatchEvent(new MouseEvent('click', opts));
              }}
            }} catch (e) {{
              try {{ el.dispatchEvent(new MouseEvent('click', {{ bubbles: true, cancelable: true }})); }} catch (err) {{}}
            }}
            return {{
              clicked: true,
              via,
              text: (el.innerText || el.title || el.getAttribute('aria-label') || '').trim().replace(/\\s+/g, ' ').slice(0, 60),
              rect: {{ x: cx, y: cy }},
            }};
          }};

          // 策略 1：自定义选择器
          if (customSel && !shouldSkip('custom_selector')) {{
            const el = document.querySelector(customSel);
            const r = tryClick(el, 'custom_selector');
            if (r) return r;
          }}

          // 策略 2：雨课堂/常见网课顶部或角落明确命名的 `>` 翻页箭头按钮
          if (!shouldSkip('top_next_arrow')) {{
            const arrowSelectors = [
              '[class*="next-unit"]',
              '[class*="nextUnit"]',
              '[class*="next-leaf"]',
              '[class*="nextLeaf"]',
              '[class*="next-btn"]',
              '[class*="nextBtn"]',
              '.el-icon-arrow-right',
              'button[title*="下一"]',
              'span[title*="下一"]',
              'a[title*="下一"]',
              'div[title*="下一"]',
              '[aria-label*="下一"]',
            ];
            for (const sel of arrowSelectors) {{
              const nodes = Array.from(document.querySelectorAll(sel));
              for (const node of nodes) {{
                if (isInsidePlayer(node)) continue;
                const rect = node.getBoundingClientRect();
                if (rect.left > 240 && rect.top < 260) {{
                  const target = node.closest('button, a, [role="button"], span, div') || node;
                  const r = tryClick(target, 'top_next_arrow');
                  if (r) return r;
                }}
              }}
            }}
          }}

          // 策略 2.5：雨课堂顶部右侧紧邻“详情/完成度”的一对 < > 翻页图标按钮（支持 div/button/span/i/svg/a，严格父子去重）
          if (!shouldSkip('top_right_pager_pair')) {{
            const minLeft = Math.max(300, window.innerWidth * 0.55);
            const rawIcons = Array.from(document.querySelectorAll('button, div, span, i, svg, a')).filter(el => {{
              if (!isVisible(el) || isInsidePlayer(el)) return false;
              const rect = el.getBoundingClientRect();
              if (rect.top < 40 || rect.top > 240 || rect.left < minLeft) return false;
              if (rect.width > 52 || rect.height > 52 || rect.width < 10 || rect.height < 10) return false;
              const txt = (el.innerText || '').trim();
              if (!(txt === '' || txt === '>' || txt === '›' || txt === '❯' || txt === '<' || txt === '‹')) return false;
              // 必须是空纯图标容器（含 svg/i 或单箭头字符），排除空白布局 div
              if (txt === '' && !el.querySelector('svg, i, path') && el.tagName !== 'SVG' && el.tagName !== 'I') return false;
              return true;
            }});
            const topRightIcons = rawIcons.filter(el => !rawIcons.some(other => other !== el && other.contains(el)));
            if (topRightIcons.length >= 2) {{
              topRightIcons.sort((a, b) => a.getBoundingClientRect().left - b.getBoundingClientRect().left);
              for (let i = topRightIcons.length - 1; i >= 1; i--) {{
                const rightBtn = topRightIcons[i];
                const leftBtn = topRightIcons[i - 1];
                const r1 = leftBtn.getBoundingClientRect();
                const r2 = rightBtn.getBoundingClientRect();
                if (Math.abs(r1.top - r2.top) < 16 && r2.left >= r1.right - 2 && (r2.left - r1.right) < 56) {{
                  const target = resolveClickable(rightBtn);
                  if (isDisabled(target)) break;
                  const r = tryClick(target, 'top_right_pager_pair');
                  if (r) return r;
                  break;
                }}
              }}
            }}
          }}

          // 策略 3：左侧课程目录扁平遍历（支持 class/aria/背景色含父级/当前小节标题文本 四重定位，完美跨章节！）
          if (!shouldSkip('sidebar_flat_next')) {{
            // 先提取当前页面主标题用于文本匹配兜底
            let pageUnitTitle = '';
            const ignoreTitles = new Set(['目录', '讨论区', '课程', '学习空间', '详情']);
            const headingNodes = Array.from(document.querySelectorAll(
              '.title-fl, .leaf-title, .course-title, [class*="header"] h1, [class*="header"] h2, main h1, main h2, [class*="title"]'
            ));
            for (const h of headingNodes) {{
              if (!isVisible(h)) continue;
              const hr = h.getBoundingClientRect();
              if (hr.left < 240 || hr.top > 240) continue;
              const t = (h.innerText || '').trim().split('\\n')[0].trim();
              if (t && t.length >= 3 && t.length <= 80 && !ignoreTitles.has(t)) {{
                pageUnitTitle = t.replace(/^(视频|作业|测验|图文|课堂|讨论|习题)\\s*/, '').trim();
                break;
              }}
            }}

            const rawSidebarNodes = Array.from(document.querySelectorAll(
              '[class*="leaf"], [class*="unit"], [class*="catalog"] li, [class*="menu"] li, [class*="tree"] [class*="node"], [class*="chapter"] li, [class*="section"] li, aside li, aside div, nav li, nav div'
            )).filter(el => {{
              if (!isVisible(el)) return false;
              const rect = el.getBoundingClientRect();
              if (rect.left > 420 || rect.width < 80 || rect.width > 420 || rect.height < 22 || rect.height > 96) return false;
              const txt = (el.innerText || '').trim().replace(/\\s+/g, ' ');
              if (!txt || txt.length < 3 || txt.length > 120) return false;
              if (txt.includes('搜索学习单元') || txt.startsWith('完成度')) return false;
              return /^(视频|作业|测验|图文|课堂|讨论|习题|课件|章节)\\b/.test(txt)
                || /^(视频|作业|测验|图文|课堂|讨论|习题)/.test(txt)
                || (Boolean(el.closest('[class*="catalog"], [class*="sidebar"], [class*="menu"], [class*="tree"], aside, nav')) && !el.querySelector('ul, ol'));
            }});

            // 仅保留最内层目录项，避免父容器重复进入列表
            const leaves = rawSidebarNodes.filter(el => !rawSidebarNodes.some(other => other !== el && el.contains(other)));
            leaves.sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top);

            const isBlueHighlight = (el) => {{
              let cur = el;
              for (let depth = 0; depth < 3 && cur; depth++) {{
                const cr = cur.getBoundingClientRect();
                if (cr.width >= 120) {{
                  const bg = window.getComputedStyle(cur).backgroundColor || '';
                  const m = bg.match(/rgba?\\(\\s*(\\d+)\\s*,\\s*(\\d+)\\s*,\\s*(\\d+)(?:\\s*,\\s*([\\d.]+))?\\s*\\)/);
                  if (m) {{
                    const r = Number(m[1]), g = Number(m[2]), b = Number(m[3]), a = m[4] === undefined ? 1 : Number(m[4]);
                    if (a > 0.2 && b >= 180 && b - r >= 40) return true;
                  }}
                }}
                cur = cur.parentElement;
              }}
              return false;
            }};

            if (leaves.length >= 2) {{
              // 优先级 1：明确 active/selected/current/playing 类名或 aria-current
              let activeIdx = leaves.findIndex(el => {{
                let cur = el;
                for (let d = 0; d < 3 && cur; d++) {{
                  const cls = getCls(cur);
                  if (/active|selected|current|playing|is-current/i.test(cls) || cur.getAttribute('aria-current') === 'true') {{
                    return true;
                  }}
                  cur = cur.parentElement;
                }}
                return false;
              }});

              // 优先级 2：当前页面小节标题精准文本匹配（最不受皮肤/主题色影响）
              if (activeIdx < 0 && pageUnitTitle) {{
                const normPage = pageUnitTitle.replace(/\\s+/g, '');
                activeIdx = leaves.findIndex(el => {{
                  const normTxt = (el.innerText || '').replace(/^(视频|作业|测验|图文|课堂|讨论|习题)\\s*/, '').replace(/\\s+/g, '');
                  return normTxt && (normTxt.includes(normPage) || normPage.includes(normTxt));
                }});
              }}

              // 优先级 3：整行蓝色高亮背景兜底（要求宽度 >= 120px，避免误判小徽章）
              if (activeIdx < 0) {{
                activeIdx = leaves.findIndex(el => isBlueHighlight(el));
              }}

              // 优先选择当前节之后第一个“未完成”的目录项，跳过已经打对勾（已完成）的视频
              if (activeIdx >= 0 && activeIdx + 1 < leaves.length) {{
                const isLeafCompleted = (el) => {{
                  const cls = getCls(el).toLowerCase();
                  if (/is-finish|finished|completed|done|checked/.test(cls)) return true;
                  const icon = el.querySelector('[class*="finish"], [class*="complete"], [class*="done"], [class*="check"], .el-icon-circle-check, .el-icon-success');
                  if (icon && isVisible(icon)) return true;
                  // 雨课堂右侧绿色/蓝色已完成圆圈对勾 SVG（严格限定在目录项右侧 60% 之后，不误伤左侧图标）
                  const elRect = el.getBoundingClientRect();
                  const svgs = Array.from(el.querySelectorAll('svg, i')).filter(isVisible);
                  for (const sv of svgs) {{
                    const sr = sv.getBoundingClientRect();
                    if (sr.left < elRect.left + elRect.width * 0.6) continue;
                    const st = window.getComputedStyle(sv);
                    const color = (st.color || '') + ' ' + (st.fill || '') + ' ' + (sv.getAttribute('fill') || '');
                    const m = color.match(/rgba?\\(\\s*(\\d+)\\s*,\\s*(\\d+)\\s*,\\s*(\\d+)/);
                    if (m) {{
                      const r = Number(m[1]), g = Number(m[2]), b = Number(m[3]);
                      const isGreenCheck = g >= 140 && g - r >= 25;
                      const isBlueCheck = b >= 180 && b - r >= 40 && r < 140;
                      if (isGreenCheck || isBlueCheck) return true;
                    }}
                  }}
                  return false;
                }};
                let nextIdx = -1;
                for (let j = activeIdx + 1; j < leaves.length; j++) {{
                  if (!isLeafCompleted(leaves[j])) {{
                    nextIdx = j;
                    break;
                  }}
                }}
                if (nextIdx < 0) nextIdx = activeIdx + 1;
                const r = tryClick(leaves[nextIdx], 'sidebar_flat_next');
                if (r) return r;
              }}
            }}
          }}

          // 策略 4：通用“下一节/下一集/下一页/Next”文字按钮（兼容雨课堂/超星/智慧树/U校园）
          if (!shouldSkip('keyword_match')) {{
            const keywords = ['下一节', '下一集', '下一讲', '下一章', '下一页', '下一单元', '下一步', '进入下一节', '下一个', '继续学习', '下节', 'Next Page', 'Next', 'Continue'];
            const btns = Array.from(document.querySelectorAll('button, a, [role="button"], .next, [class*="next"], [class*="Next"]'));
            for (const el of btns) {{
              if (isInsidePlayer(el)) continue;
              const txt = ((el.innerText || '') + ' ' + (el.title || '') + ' ' + (el.getAttribute('aria-label') || '')).trim();
              if (keywords.some(k => txt.includes(k))) {{
                const r = tryClick(el, 'keyword_match');
                if (r) return r;
              }}
            }}
          }}

          // 策略 5：仅限目录/播放列表容器内的 active 下一兄弟兜底（绝不误点正文区的知识导引/讨论区标签）
          if (!shouldSkip('playlist_next_sibling')) {{
            const containers = Array.from(document.querySelectorAll(
              'aside, nav, [class*="catalog"], [class*="sidebar"], [class*="chapter"], [class*="playlist"], [class*="menu"], [class*="tree"]'
            ));
            for (const box of containers) {{
              const active = box.querySelector('.active, .current, .selected, [class*="active"], [class*="playing"]');
              if (active && active.nextElementSibling) {{
                const r = tryClick(active.nextElementSibling, 'playlist_next_sibling');
                if (r) return r;
              }}
            }}
          }}

          return {{ clicked: false, reason: '未找到可点击的下一节按钮或下一章节目录项' }};
        }})();
        """
        return self.evaluate(js) or {"clicked": False, "reason": "evaluate 返回空"}

    def submit_whole_paper(
        self,
        answers: List[Dict[str, Any]],
        submit: bool = True,
    ) -> Dict[str, Any]:
        """整卷作答：按题号定位每道题的容器→逐题勾选/填空→回读校验→点交卷并处理确认框。"""
        if getattr(self, "ws", None) is None:
            return {"ok": False, "stage": "connect", "error": "网页端尚未连接"}
        answers_json = json.dumps(answers or [], ensure_ascii=True)
        apply_body = r"""
  const kit = __csPaperKit;
  const sleep = kit.sleep;
  const answers = __ANSWERS__;
  const __csPaceOn = __PACE_ON__;
  const __pace = (a, b) => __csPaceOn ? Math.round(a + Math.random() * (b - a)) : a;
  if (!Array.isArray(answers) || !answers.length) return { ok: false, error: 'answers 为空：整卷作答必须提供每一题的答案' };
  const before = kit.scanQuestions();
  if (before.length < 2) return { ok: false, error: '当前页面未识别到整卷多题（识别到 ' + before.length + ' 题）' };
  const byIndex = new Map(before.map((r) => [r.index, r]));
  const expectations = [];
  const errors = [];
  const seen = new Set();
  for (const ans of answers) {
    if (!ans || typeof ans !== 'object') { errors.push('answers 中存在非对象项'); continue; }
    const rawIndex = ans.index !== undefined ? ans.index : (ans.question_index !== undefined ? ans.question_index : ans.question_number);
    const idx = Number(rawIndex);
    if (!Number.isFinite(idx) || !Number.isInteger(idx)) { errors.push('答案缺少有效题号 index: ' + JSON.stringify(ans).slice(0, 80)); continue; }
    if (seen.has(idx)) { errors.push('第' + idx + '题重复作答'); continue; }
    seen.add(idx);
    const rec = byIndex.get(idx);
    if (!rec) { errors.push('第' + idx + '题在页面上不存在（页面共 ' + before.length + ' 题）'); continue; }
    if (rec.opts.length >= 2) {
      let rawSel = ans.selected_options;
      if (rawSel === undefined || rawSel === null) rawSel = [];
      if (!Array.isArray(rawSel)) rawSel = [rawSel];
      const wanted = rawSel.map((x) => String(x == null ? '' : x).trim()).filter((x) => x.length > 0);
      if (!wanted.length) { errors.push('第' + idx + '题是选择题，但 selected_options 为空'); continue; }
      if ((rec.type === 'single' || rec.type === 'judge') && wanted.length > 1) {
        errors.push('第' + idx + '题是单选题/判断题，只允许选 1 项，收到 ' + wanted.length + ' 项');
        continue;
      }
      const desired = [];
      let bad = false;
      for (const w of wanted) {
        let hit = null;
        const lm = w.match(/^([A-Ha-h])(?:\s*$|[\.、．:：\)）]\s*.*$)/);
        if (lm) {
          const letter = lm[1].toUpperCase();
          hit = rec.opts.find((o) => o.label === letter) || null;
        }
        if (!hit) {
          const wl = w.replace(/\s+/g, '').toLowerCase();
          hit = rec.opts.find((o) => {
            const t = String(o.text || '').replace(/\s+/g, '').toLowerCase();
            return t && (t === wl || t.includes(wl) || wl.includes(t));
          }) || null;
        }
        if (!hit) { errors.push('第' + idx + '题找不到选项「' + w + '」'); bad = true; continue; }
        if (!desired.includes(hit.label)) desired.push(hit.label);
      }
      if (bad) continue;
      if (rec.type === 'multiple') {
        for (const opt of rec.opts) {
          if (kit.optionChecked(opt) && !desired.includes(opt.label)) {
            try { if (opt.inp && !opt.inp.disabled) opt.inp.click(); else opt.node.click(); }
            catch (e) { errors.push('第' + idx + '题取消选项 ' + opt.label + ' 失败: ' + e); }
            await sleep(__pace(120, 380));
          }
        }
      }
      for (const label of desired) {
        const opt = rec.opts.find((o) => o.label === label);
        if (kit.optionChecked(opt)) continue;
        try { if (opt.inp && !opt.inp.disabled) opt.inp.click(); else opt.node.click(); }
        catch (e) { errors.push('第' + idx + '题点击选项 ' + label + ' 失败: ' + e); }
        await sleep(__pace(220, 620));
      }
      expectations.push({ index: idx, kind: 'choice', labels: desired.slice().sort() });
    } else {
      const answerText = String(ans.text_answer === undefined || ans.text_answer === null ? '' : ans.text_answer).trim();
      const parts = answerText.split(/\|\||\n/).map((x) => x.trim()).filter((x) => x.length > 0);
      if (!parts.length) { errors.push('第' + idx + '题需要填写 text_answer，但为空'); continue; }
      if (parts.length > rec.ti.length) { errors.push('第' + idx + '题给了 ' + parts.length + ' 个空的答案，页面只有 ' + rec.ti.length + ' 个输入框'); continue; }
      for (let i = 0; i < parts.length; i++) {
        const inp = rec.ti[i];
        try {
          const win = (inp.ownerDocument && inp.ownerDocument.defaultView) || window;
          const proto = String(inp.tagName || '').toUpperCase() === 'TEXTAREA' ? win.HTMLTextAreaElement.prototype : win.HTMLInputElement.prototype;
          const desc = Object.getOwnPropertyDescriptor(proto, 'value');
          if (desc && desc.set) desc.set.call(inp, parts[i]); else inp.value = parts[i];
          inp.dispatchEvent(new win.Event('input', { bubbles: true }));
          inp.dispatchEvent(new win.Event('change', { bubbles: true }));
          inp.dispatchEvent(new win.Event('blur', { bubbles: true }));
        } catch (e) { errors.push('第' + idx + '题填写第 ' + (i + 1) + ' 空失败: ' + e); }
        await sleep(__pace(140, 420));
      }
      expectations.push({ index: idx, kind: 'text', parts });
    }
    // 拟人节奏：每答完一题随机停顿，模拟真实作答耗时，避免整卷几十秒内被一次性刷完
    await sleep(__pace(450, 1100));
  }
  await sleep(__pace(700, 1400));
  const after = kit.scanQuestions();
  const byAfter = new Map(after.map((r) => [r.index, r]));
  const applied = [];
  for (const exp of expectations) {
    const rec = byAfter.get(exp.index);
    if (!rec) { errors.push('回读校验：第' + exp.index + '题消失了'); continue; }
    let selected = [];
    let values = [];
    try { values = rec.ti.map((inp) => String(inp.value || '').trim()); } catch (e) {}
    let matched = false;
    if (exp.kind === 'choice') {
      selected = rec.opts.filter((o) => kit.optionChecked(o)).map((o) => o.label).sort();
      matched = JSON.stringify(selected) === JSON.stringify(exp.labels);
    } else {
      const actual = [];
      for (let i = 0; i < exp.parts.length; i++) actual.push(values[i] || '');
      values = actual;
      matched = exp.parts.every((v, i) => String(actual[i] || '') === v);
    }
    if (!matched) {
      errors.push('第' + exp.index + '题填写后回读不一致' + (exp.kind === 'choice'
        ? ('（期望 ' + exp.labels.join('') + '，实际 ' + (selected.join('') || '未选') + '）')
        : '（期望文本未完整落入输入框）'));
    }
    applied.push({ index: exp.index, type: rec.type, selected_options: selected, text_values: values, matched });
  }
  return { ok: errors.length === 0 && expectations.length > 0 && applied.every((a) => a.matched), applied, errors };
"""
        apply_body = apply_body.replace("__PACE_ON__", "true" if self.humanize else "false")
        apply_js = "(async () => {\n" + _PAPER_KIT_JS + apply_body.replace("__ANSWERS__", answers_json) + "\n})()"
        paper_timeout = max(25.0, len(answers or []) * 2.5 + 15.0)
        apply_res = self.evaluate(apply_js, timeout=paper_timeout) or {}
        if not isinstance(apply_res, dict):
            apply_res = {"ok": False, "errors": ["填写脚本返回非对象"]}
        if not apply_res.get("ok"):
            return {
                "ok": False,
                "stage": "apply",
                "error": "整卷填写/回读校验失败，尚未点击交卷：" + "；".join(str(x) for x in (apply_res.get("errors") or ["未知错误"]))[:1200],
                "applied": apply_res.get("applied") or [],
            }
        if not submit:
            return {"ok": True, "stage": "apply", "submitted": False, "applied": apply_res.get("applied") or []}
        def _paper_js(body: str) -> str:
            return "(async () => {\n" + _PAPER_KIT_JS + body + "\n})()"

        # 第一步：只定位【交卷】按钮并返回顶层视口坐标，不点击
        locate_body = r"""
  const kit = __csPaperKit;
  const docs = kit.collectDocs();
  const labelOf = (el) => {
    try { return kit.norm(el.innerText || el.textContent || '').replace(/\s+/g, ''); } catch (e) { return ''; }
  };
  const toViewport = (el) => {
    const r = el.getBoundingClientRect();
    let absLeft = r.left, absTop = r.top;
    let win = el.ownerDocument && el.ownerDocument.defaultView;
    let depth = 0;
    while (win && win.frameElement && depth < 8) {
      const fr = win.frameElement.getBoundingClientRect();
      absLeft += fr.left; absTop += fr.top;
      win = win.frameElement.ownerDocument && win.frameElement.ownerDocument.defaultView;
      depth++;
    }
    return { x: Math.round(absLeft + r.width / 2), y: Math.round(absTop + r.height / 2), left: Math.round(absLeft), top: Math.round(absTop), width: Math.round(r.width), height: Math.round(r.height) };
  };
  const visibleButtons = () => docs.flatMap((d) => {
    try { return Array.from(d.querySelectorAll('button, [role="button"], .el-button, a')); } catch (e) { return []; }
  }).filter((el) => {
    try { return kit.isVisible(el) && !kit.isExcluded(el) && !el.disabled && !/disabled/i.test(kit.clsOf(el)); } catch (e) { return false; }
  });
  const buttons = visibleButtons();
  let top = null;
  let topLabel = '';
  for (const want of ['交卷', '提交试卷', '提交答卷', '完成考试']) {
    const hit = buttons.find((el) => labelOf(el) === want);
    if (hit) { top = hit; topLabel = want; break; }
  }
  if (!top) {
    return { found: false, reason: '未找到【交卷】按钮', visible_labels: buttons.map(labelOf).filter((x) => x && x.length <= 20).slice(0, 20) };
  }
  try { top.scrollIntoView({ block: 'center', inline: 'center' }); } catch (e) {}
  await kit.sleep(420);
  const rect = toViewport(top);
  let domClicked = false;
  if (__CLICK__) {
    try { top.click(); domClicked = true; } catch (e) {}
    await kit.sleep(380);
  }
  return { found: true, label: topLabel, rect, dom_clicked: domClicked, url_before: String(location.href || '') };
"""
        # 第二步：只定位确认框里的【确认交卷/确定】按钮并返回坐标（排除顶部的原交卷按钮）
        confirm_body = r"""
  const kit = __csPaperKit;
  const docs = kit.collectDocs();
  const topRect = __TOPRECT__;
  const labelOf = (el) => {
    try { return kit.norm(el.innerText || el.textContent || '').replace(/\s+/g, ''); } catch (e) { return ''; }
  };
  const toViewport = (el) => {
    const r = el.getBoundingClientRect();
    let absLeft = r.left, absTop = r.top;
    let win = el.ownerDocument && el.ownerDocument.defaultView;
    let depth = 0;
    while (win && win.frameElement && depth < 8) {
      const fr = win.frameElement.getBoundingClientRect();
      absLeft += fr.left; absTop += fr.top;
      win = win.frameElement.ownerDocument && win.frameElement.ownerDocument.defaultView;
      depth++;
    }
    return { x: Math.round(absLeft + r.width / 2), y: Math.round(absTop + r.height / 2), left: Math.round(absLeft), top: Math.round(absTop), width: Math.round(r.width), height: Math.round(r.height) };
  };
  let allText = '';
  try { allText = docs.map((d) => d.body ? (d.body.innerText || '') : '').join('\n'); } catch (e) {}
  const hint = /确定.*?(交卷|提交)|提交后?(无法|不能|不可)|是否.*?(交卷|提交)|确认.*?(交卷|提交)/.test(allText);
  if (!hint) return { found: false, hint: false };
  const vis = docs.flatMap((d) => {
    try { return Array.from(d.querySelectorAll('button, [role="button"], .el-button, a')); } catch (e) { return []; }
  }).filter((el) => {
    try { return kit.isVisible(el) && !kit.isExcluded(el) && !el.disabled && !/disabled/i.test(kit.clsOf(el)); } catch (e) { return false; }
  });
  const sameAsTop = (el) => {
    try {
      const rc = toViewport(el);
      return Math.abs(rc.x - topRect.x) <= 8 && Math.abs(rc.y - topRect.y) <= 8;
    } catch (e) { return false; }
  };
  let btn = null;
  let hitLabel = '';
  for (const want of ['交卷', '确认交卷', '确定交卷', '确认提交', '立即交卷', '确定', '确认']) {
    const hits = vis.filter((el) => labelOf(el) === want && !sameAsTop(el));
    if (hits.length) { btn = hits[hits.length - 1]; hitLabel = want; break; }
  }
  if (!btn) return { found: false, hint: true };
  try { btn.scrollIntoView({ block: 'center', inline: 'center' }); } catch (e) {}
  await kit.sleep(380);
  return { found: true, hint: true, label: hitLabel, rect: toViewport(btn) };
"""
        if self.humanize:
            # 整卷填完到交卷之间像人一样停顿一会儿
            time.sleep(random.uniform(1.4, 3.6))
        loc = self.evaluate(_paper_js(locate_body.replace("__CLICK__", "false"))) or {}
        if not isinstance(loc, dict) or not loc.get("found"):
            return {
                "ok": False,
                "stage": "submit",
                "submitted": False,
                "applied": apply_res.get("applied") or [],
                "error": "已填好整卷但未能定位【交卷】按钮：" + str((loc or {}).get("reason") if isinstance(loc, dict) else loc),
                "details": loc,
            }
        rect = loc.get("rect") or {}
        url_before = str(loc.get("url_before") or "")
        clicked_label = str(loc.get("label") or "交卷")
        confirm_clicks: List[str] = []
        real_clicked = False
        try:
            rw = float(rect.get("width") or 0)
            rh = float(rect.get("height") or 0)
            if rw > 2 and rh > 2:
                real_clicked = self.dispatch_mouse_click(
                    float(rect.get("x") or 0) + random.uniform(-0.18, 0.18) * rw,
                    float(rect.get("y") or 0) + random.uniform(-0.18, 0.18) * rh,
                )
        except Exception:
            real_clicked = False
        time.sleep(random.uniform(0.6, 0.95))
        dom_fallback_done = False
        if not real_clicked:
            # 坐标不可用时退回 DOM click 交卷
            self.evaluate(_paper_js(locate_body.replace("__CLICK__", "true")))
            dom_fallback_done = True
            time.sleep(random.uniform(0.55, 0.85))
        top_json = json.dumps(rect, ensure_ascii=True)
        cf: Dict[str, Any] = {}
        for round_i in range(3):
            try:
                cf = self.evaluate(_paper_js(confirm_body.replace("__TOPRECT__", top_json))) or {}
            except Exception:
                cf = {}
            if isinstance(cf, dict) and cf.get("found"):
                cr = cf.get("rect") or {}
                cw = float(cr.get("width") or 0)
                ch = float(cr.get("height") or 0)
                if cw > 2 and ch > 2:
                    # 确认框按钮同样用受信任的真实鼠标点击
                    self.dispatch_mouse_click(
                        float(cr.get("x") or 0) + random.uniform(-0.18, 0.18) * cw,
                        float(cr.get("y") or 0) + random.uniform(-0.18, 0.18) * ch,
                    )
                    confirm_clicks.append(str(cf.get("label") or ""))
                    time.sleep(random.uniform(0.8, 1.25))
                    continue
            # 没发现确认框：真实点击可能没被页面响应 → 第一轮退回 DOM click 再观察一次
            if round_i == 0 and not dom_fallback_done:
                reacted = False
                try:
                    st = self.probe_state() or {}
                    now_url = str(st.get("url") or "")
                    quiz_now = bool((st.get("quiz") or {}).get("detected"))
                    if now_url and url_before and now_url != url_before:
                        reacted = True
                    if st and not quiz_now:
                        reacted = True
                except Exception:
                    pass
                if not reacted:
                    self.evaluate(_paper_js(locate_body.replace("__CLICK__", "true")))
                    dom_fallback_done = True
                    time.sleep(random.uniform(0.6, 0.95))
                    continue
            break
        # 等待页面真正离开作答态（URL 变化，或不再识别到可作答题目）
        deadline = time.time() + 6.0
        last_state: Dict[str, Any] = {}
        left_exam = False
        while time.time() < deadline:
            time.sleep(0.5)
            try:
                last_state = self.probe_state() or {}
            except Exception:
                last_state = {}
            url_now = str(last_state.get("url") or "")
            sec_after = last_state.get("security_check") or {}
            if sec_after.get("detected"):
                return {
                    "ok": False,
                    "stage": "security_check",
                    "submitted": False,
                    "security_check": True,
                    "security_reason": str(sec_after.get("reason") or "交卷后弹出安全核验"),
                    "applied": apply_res.get("applied") or [],
                    "clicked_label": clicked_label,
                    "confirm_clicks": confirm_clicks,
                    "url_before": url_before,
                    "url_after": url_now,
                    "quiz_after": False,
                    "left_exam": False,
                    "click_method": "cdp-mouse" if real_clicked else "dom",
                    "error": "点击【交卷】后页面弹出安全核验，尚未完成交卷，请手动完成核验后继续。",
                }
            quiz_now = bool((last_state.get("quiz") or {}).get("detected"))
            if url_now and url_before and url_now != url_before:
                left_exam = True
                break
            if not quiz_now and last_state:
                left_exam = True
                break
        submit_ok = bool(confirm_clicks) or left_exam
        result = {
            "ok": bool(submit_ok and left_exam),
            "stage": "submit",
            "submitted": bool(submit_ok and left_exam),
            "applied": apply_res.get("applied") or [],
            "clicked_label": clicked_label,
            "confirm_clicks": confirm_clicks,
            "url_before": url_before,
            "url_after": last_state.get("url"),
            "quiz_after": bool((last_state.get("quiz") or {}).get("detected")),
            "left_exam": left_exam,
            "click_method": "cdp-mouse" if real_clicked else "dom",
        }
        if not result["ok"]:
            if not confirm_clicks:
                result["error"] = "已点击【交卷】但既未出现确认框、页面也未变化，可能按钮未生效，请核对页面后重试。"
            else:
                result["error"] = "已点击交卷并确认，但页面仍停留在作答态，请核对是否还有未答题或弹窗阻止了交卷。"
        return result

    def submit_quiz_answer(
        self,
        selected_options: Optional[List[str]] = None,
        text_answer: str = "",
    ) -> Dict[str, Any]:
        """在网页端自动勾选选项（含单选/多选/判断题同义词）、填写单空或多空填空题，并在框架响应后点击提交。"""
        opts_json = json.dumps(selected_options or [], ensure_ascii=False)
        txt_json = json.dumps(text_answer or "", ensure_ascii=False)
        js = f"""
        (async () => {{
          const targets = {opts_json};
          const textAnswer = {txt_json};
          const clickedOptions = [];

          const collectDocs = (root, out = []) => {{
            if (!root || out.includes(root)) return out;
            out.push(root);
            for (const f of Array.from(root.querySelectorAll('iframe'))) {{
              try {{ if (f.contentDocument) collectDocs(f.contentDocument, out); }} catch (e) {{}}
            }}
            return out;
          }};
          const docs = collectDocs(document);
          const isVisible = (el) => {{
            if (!el) return false;
            const win = (el.ownerDocument && el.ownerDocument.defaultView) || window;
            const s = win.getComputedStyle(el);
            if (s.display === 'none' || s.visibility === 'hidden' || Number(s.opacity) === 0) return false;
            const r = el.getBoundingClientRect();
            return r.width > 2 && r.height > 2;
          }};
          const isInExcludedZone = (el) => {{
            let p = el;
            while (p && p !== (el.ownerDocument && el.ownerDocument.body)) {{
              const tag = (p.tagName || '').toLowerCase();
              if (tag === 'aside' || tag === 'nav') return true;
              const cls = (typeof p.className === 'string' ? p.className : ((p.getAttribute && p.getAttribute('class')) || '')).toLowerCase();
              if (/comment|discuss|guide|transcript|caption|subtitle|outline|catalog|sidebar|menu|chapter-list|unit-list|tree/.test(cls)) return true;
              p = p.parentElement;
            }}
            return false;
          }};

          const trueGroup = ['对', '正确', '√', '✓', 'true', 't', 'yes', '是'];
          const falseGroup = ['错', '错误', '×', '✗', '✕', 'false', 'f', 'no', '否'];
          const inGroup = (val, group) => {{
            const low = String(val || '').trim().toLowerCase();
            return group.some(g => low === g || low.startsWith(g + ' ') || low.endsWith(' ' + g));
          }};
          const sameJudgeMeaning = (want, nodeText) => {{
            if (inGroup(want, trueGroup) && inGroup(nodeText, trueGroup)) return true;
            if (inGroup(want, falseGroup) && inGroup(nodeText, falseGroup)) return true;
            return false;
          }};

          const rawOptionNodes = docs.flatMap(d => Array.from(d.querySelectorAll(
            'label, li, .option, .el-radio, .el-checkbox, [role="radio"], [role="checkbox"], [class*="option"], [class*="Option"], [class*="choice"], [class*="Choice"]'
          ))).filter(el => isVisible(el) && !isInExcludedZone(el));
          // 保留最内层具体选项节点，避免匹配到包裹所有选项的外层列表容器
          const optionNodes = rawOptionNodes.filter(el => !rawOptionNodes.some(other => other !== el && el.contains(other)));
          for (const want of targets) {{
            const w = String(want || '').trim();
            if (!w) continue;
            const letterOnly = /^[A-Ha-h]$/.test(w) ? w.toUpperCase() : null;
            let matched = false;
            for (const node of optionNodes) {{
              const txt = (node.innerText || '').trim();
              if (!txt) continue;
              const hit = letterOnly
                ? new RegExp('^' + letterOnly + '([\\.、:\\s）\\)]|$)').test(txt)
                : (txt === w || sameJudgeMeaning(w, txt) || (w.length >= 2 && txt.includes(w)));
              if (hit) {{
                const inp = node.querySelector('input[type="radio"], input[type="checkbox"]');
                if (inp) {{
                  if (!inp.checked) inp.click();
                }} else {{
                  node.click();
                }}
                clickedOptions.push(w);
                matched = true;
                break;
              }}
            }}
            if (!matched && letterOnly) {{
              const idx = letterOnly.charCodeAt(0) - 65;
              const inputs = docs.flatMap(d => Array.from(d.querySelectorAll('input[type="radio"], input[type="checkbox"]'))).filter(el => isVisible(el) && !isInExcludedZone(el) && !el.disabled);
              if (inputs[idx]) {{
                if (!inputs[idx].checked) inputs[idx].click();
                clickedOptions.push(w);
              }}
            }}
          }}

          let filledCount = 0;
          if (textAnswer) {{
            const isNonQuizInput = (el) => {{
              const ph = String(el.placeholder || el.getAttribute('aria-label') || '').trim();
              return /(搜索|查找|观点|评论|弹幕|讨论)/.test(ph);
            }};
            const boxes = docs
              .flatMap(d => Array.from(d.querySelectorAll('textarea, input[type="text"], input:not([type])')))
              .filter(el => isVisible(el) && !isInExcludedZone(el) && !el.disabled && !el.readOnly && !isNonQuizInput(el));
            const setControlledValue = (box, val) => {{
              const win = (box.ownerDocument && box.ownerDocument.defaultView) || window;
              const proto = box.tagName === 'TEXTAREA' ? win.HTMLTextAreaElement.prototype : win.HTMLInputElement.prototype;
              const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
              box.focus();
              if (setter) setter.call(box, val);
              else box.value = val;
              box.dispatchEvent(new Event('input', {{ bubbles: true }}));
              box.dispatchEvent(new Event('change', {{ bubbles: true }}));
              box.dispatchEvent(new Event('blur', {{ bubbles: true }}));
            }};
            if (boxes.length === 1) {{
              setControlledValue(boxes[0], textAnswer);
              filledCount = 1;
            }} else if (boxes.length > 1) {{
              const parts = textAnswer.includes('||')
                ? textAnswer.split('||').map(s => s.trim())
                : textAnswer.split(/\\r?\\n/).map(s => s.trim()).filter(Boolean);
              const vals = parts.length > 1 ? parts : [textAnswer];
              for (let i = 0; i < Math.min(boxes.length, vals.length); i++) {{
                setControlledValue(boxes[i], vals[i]);
                filledCount++;
              }}
            }}
          }}

          // 等待 180ms 让 Vue/React 响应式解除提交按钮的 disabled 状态
          await new Promise(r => setTimeout(r, 180));

          const submitKeywords = ['提交答案', '核对答案', '提交', '交卷', '确认提交', '确定', '确认', '继续播放', 'Submit', 'Check', 'OK', '下一题'];
          const btns = docs.flatMap(d => Array.from(d.querySelectorAll('button, input[type="submit"], a, [role="button"]'))).filter(el => {{
            if (!isVisible(el) || isInExcludedZone(el)) return false;
            if (el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
            const cls = typeof el.className === 'string' ? el.className : ((el.getAttribute && el.getAttribute('class')) || '');
            return !/disabled|is-disabled/i.test(cls);
          }});
          let submitted = false;
          let submitLabel = '';
          let submitRect = null;
          let chosenBtn = null;
          for (const kw of submitKeywords) {{
            chosenBtn = btns.find(btn => {{
              const t = ((btn.innerText || btn.value || '') + ' ' + (btn.title || '')).trim();
              return t.length <= 24 && t.includes(kw);
            }}) || null;
            if (chosenBtn) break;
          }}
          if (chosenBtn) {{
            const btn = chosenBtn;
            const t = ((btn.innerText || btn.value || '') + ' ' + (btn.title || '')).trim();
            submitted = true;
            submitLabel = t.slice(0, 30);
            try {{ btn.scrollIntoView({{ block: 'center', inline: 'center' }}); }} catch (e) {{}}
            await new Promise(r => setTimeout(r, 380));
            try {{
              const r = btn.getBoundingClientRect();
              let absLeft = r.left, absTop = r.top;
              let win = btn.ownerDocument && btn.ownerDocument.defaultView;
              let depth = 0;
              while (win && win.frameElement && depth < 8) {{
                const fr = win.frameElement.getBoundingClientRect();
                absLeft += fr.left;
                absTop += fr.top;
                win = win.frameElement.ownerDocument && win.frameElement.ownerDocument.defaultView;
                depth++;
              }}
              if (r.width > 2 && r.height > 2 && absLeft + r.width / 2 > 0 && absTop + r.height / 2 > 0) {{
                submitRect = {{
                  x: Math.round(absLeft + r.width / 2),
                  y: Math.round(absTop + r.height / 2),
                  width: Math.round(r.width),
                  height: Math.round(r.height),
                }};
              }}
            }} catch (e) {{}}
            if (!submitRect) btn.click();
          }}

          return {{
            ok: clickedOptions.length > 0 || filledCount > 0 || submitted,
            clicked_options: clickedOptions,
            filled_count: filledCount,
            submitted: submitted,
            submit_label: submitLabel,
            submit_rect: submitRect,
            click_method: submitRect ? 'cdp-mouse-pending' : 'dom',
          }};
        }})();
        """
        res = self.evaluate(js, await_promise=True) or {"ok": False, "clicked_options": [], "submitted": False}
        if isinstance(res, dict) and res.get("submit_rect"):
            rc = res.get("submit_rect") or {}
            ok_click = False
            try:
                # 选完选项后像人一样停顿片刻再点提交
                time.sleep(random.uniform(0.7, 1.6))
                w = float(rc.get("width") or 0)
                h = float(rc.get("height") or 0)
                tx = float(rc.get("x") or 0) + random.uniform(-0.18, 0.18) * w
                ty = float(rc.get("y") or 0) + random.uniform(-0.18, 0.18) * h
                ok_click = self.dispatch_mouse_click(tx, ty)
            except Exception:
                ok_click = False
            res["click_method"] = "cdp-mouse" if ok_click else "none"
            if not ok_click:
                # 坐标点击失败时穿透同源 iframe 退回 DOM click，保证仍能提交
                try:
                    want_json = json.dumps(str(res.get("submit_label") or ""))
                    fb = (
                        "(function(){var want=" + want_json + ";var docs=[document];"
                        "for(var di=0;di<docs.length&&di<16;di++){try{var fs=docs[di].querySelectorAll('iframe');"
                        "for(var fi=0;fi<fs.length;fi++){try{if(fs[fi].contentDocument&&docs.indexOf(fs[fi].contentDocument)<0)"
                        "docs.push(fs[fi].contentDocument);}catch(e){}}}catch(e){}}"
                        "for(var dj=0;dj<docs.length;dj++){var bs=Array.from(docs[dj].querySelectorAll("
                        "'button, input[type=\"submit\"], a, [role=\"button\"]'));"
                        "for(var i=0;i<bs.length;i++){var b=bs[i];if(b.disabled||(b.closest&&b.closest('aside, nav')))continue;"
                        "var r=b.getBoundingClientRect();if(r.width<=2||r.height<=2)continue;"
                        "var t=((b.innerText||b.value||'')+' '+(b.title||'')).trim();"
                        "if(want&&t.indexOf(want.slice(0,10))>=0){b.click();return true;}}}return false;})()"
                    )
                    if self.evaluate(fb):
                        res["click_method"] = "dom-fallback"
                except Exception:
                    pass
        return res

    def probe_feedback_and_correct_answers(self) -> Dict[str, Any]:
        """
        U 校园等支持“试做后查看正确答案并重做”的平台专用：
        自动点击“查看答案/显示答案”（若有），判断当前是否全对、是否存在“重做/再做一次”按钮，
        并尽量提取系统给出的标准答案（选项与填空词列表）。
        """
        js = r"""
        (async () => {
          const collectDocs = (root, out = []) => {
            if (!root || out.includes(root)) return out;
            out.push(root);
            for (const f of Array.from(root.querySelectorAll('iframe'))) {
              try { if (f.contentDocument) collectDocs(f.contentDocument, out); } catch (e) {}
            }
            return out;
          };
          const docs = collectDocs(document);
          const isVisible = (el) => {
            if (!el) return false;
            const win = (el.ownerDocument && el.ownerDocument.defaultView) || window;
            const s = win.getComputedStyle(el);
            if (s.display === 'none' || s.visibility === 'hidden' || Number(s.opacity) === 0) return false;
            const r = el.getBoundingClientRect();
            return r.width > 4 && r.height > 4;
          };

          // 1. 若页面有“查看答案 / 显示答案 / 参考答案”按钮，先点开以便提取正确答案
          const revealKeywords = ['查看答案', '显示答案', '参考答案', '标准答案', 'Show Answer', 'View Answer', 'Answer Key'];
          const allBtns = docs.flatMap(d => Array.from(d.querySelectorAll('button, a, span, div, [role="button"]'))).filter(isVisible);
          for (const b of allBtns) {
            const t = (b.innerText || '').trim();
            if (t.length > 0 && t.length <= 24 && revealKeywords.some(k => t.toLowerCase().includes(k.toLowerCase()))) {
              try { b.click(); } catch (e) {}
              await new Promise(r => setTimeout(r, 450));
              break;
            }
          }

          const redoKeywords = ['再做一次', '重做', '重新作答', '重新答题', '再试一次', '清空重做', 'Try Again', 'Redo', 'Retry', 'Reset'];
          const redoBtn = docs
            .flatMap(d => Array.from(d.querySelectorAll('button, a, [role="button"], span')))
            .find(el => {
              if (!isVisible(el)) return false;
              const t = (el.innerText || '').trim();
              return t.length > 0 && t.length <= 24 && redoKeywords.some(k => t.toLowerCase().includes(k.toLowerCase()));
            });

          const fullText = docs.map(d => (d.body && d.body.innerText) || '').join('\n');
          const wrongNodes = docs.flatMap(d => Array.from(d.querySelectorAll(
            '[class*="wrong"], [class*="incorrect"], [class*="error-answer"], [class*="is-wrong"], .wrong, .error'
          ))).filter(el => {
            if (!isVisible(el)) return false;
            const r = el.getBoundingClientRect();
            return r.width > 6 && r.height > 6 && r.width < 900;
          });
          const hasAllCorrectText = /((?:得分|正确率|准确率|Score)[：:\s]*100%|100\s*分|全部正确|全对|满分|All\s*correct)/i.test(fullText);
          const allCorrect = hasAllCorrectText && wrongNodes.length === 0;

          // 2. 提取正确答案（选项字母 & 填空标准答案）
          const correctOptions = [];
          const correctTexts = [];

          // 2a. 从高亮的正确选项节点提取（例如 .correct / .right-answer / [class*="correct-option"]）
          const correctNodes = docs.flatMap(d => Array.from(d.querySelectorAll(
            '[class*="correct-answer"], [class*="right-answer"], [class*="standard-answer"], [class*="answer-key"], [class*="answerText"], [class*="correctAnswer"], .correct-text, .right-text'
          ))).filter(isVisible);
          for (const node of correctNodes) {
            const raw = (node.innerText || '').trim().replace(/^(正确答案|参考答案|标准答案|Answer|Key)[：:\s]*/i, '').trim();
            if (!raw || raw.length > 200) continue;
            if (/^[A-Ha-h]([\s,，、/]*[A-Ha-h])*$/.test(raw)) {
              for (const ch of raw.toUpperCase().match(/[A-H]/g) || []) {
                if (!correctOptions.includes(ch)) correctOptions.push(ch);
              }
            } else if (!correctTexts.includes(raw)) {
              correctTexts.push(raw);
            }
          }

          // 2b. 从文本正则提取 “正确答案：B / 参考答案：environment”
          const ansRegex = /(?:正确答案|参考答案|标准答案|Correct\s*Answer|Answer\s*Key)[：:\s]+([^\n\r]{1,160})/gi;
          let m;
          while ((m = ansRegex.exec(fullText)) !== null) {
            const val = (m[1] || '').trim();
            if (!val) continue;
            if (/^[A-Ha-h]([\s,，、/]*[A-Ha-h])*$/.test(val)) {
              for (const ch of val.toUpperCase().match(/[A-H]/g) || []) {
                if (!correctOptions.includes(ch)) correctOptions.push(ch);
              }
            } else if (/^(对|正确|√|错|错误|×|True|False|T|F)$/i.test(val)) {
              if (!correctOptions.includes(val)) correctOptions.push(val);
            } else if (!correctTexts.includes(val)) {
              correctTexts.push(val);
            }
          }

          return {
            has_feedback: Boolean(redoBtn || correctOptions.length || correctTexts.length || wrongNodes.length || hasAllCorrectText),
            all_correct: Boolean(allCorrect),
            has_redo_button: Boolean(redoBtn),
            redo_label: redoBtn ? (redoBtn.innerText || '').trim().slice(0, 30) : '',
            correct_options: correctOptions.slice(0, 12),
            correct_texts: correctTexts.slice(0, 20),
            wrong_count: wrongNodes.length,
          };
        })();
        """
        return self.evaluate(js, await_promise=True) or {"has_feedback": False, "all_correct": False, "has_redo_button": False}

    def click_redo_quiz(self) -> Dict[str, Any]:
        """点击“再做一次 / 重做 / Try Again”按钮，并自动确认可能弹出的重做确认弹窗。"""
        js = r"""
        (async () => {
          const collectDocs = (root, out = []) => {
            if (!root || out.includes(root)) return out;
            out.push(root);
            for (const f of Array.from(root.querySelectorAll('iframe'))) {
              try { if (f.contentDocument) collectDocs(f.contentDocument, out); } catch (e) {}
            }
            return out;
          };
          const docs = collectDocs(document);
          const isVisible = (el) => {
            if (!el) return false;
            const win = (el.ownerDocument && el.ownerDocument.defaultView) || window;
            const s = win.getComputedStyle(el);
            if (s.display === 'none' || s.visibility === 'hidden' || Number(s.opacity) === 0) return false;
            const r = el.getBoundingClientRect();
            return r.width > 4 && r.height > 4;
          };
          const redoKeywords = ['再做一次', '重做', '重新作答', '重新答题', '再试一次', '清空重做', 'Try Again', 'Redo', 'Retry', 'Reset'];
          const redoBtn = docs
            .flatMap(d => Array.from(d.querySelectorAll('button, a, [role="button"], span')))
            .find(el => {
              if (!isVisible(el)) return false;
              const t = (el.innerText || '').trim();
              return t.length > 0 && t.length <= 24 && redoKeywords.some(k => t.toLowerCase().includes(k.toLowerCase()));
            });
          if (!redoBtn) return { clicked: false, reason: '未找到重做按钮' };
          redoBtn.click();
          await new Promise(r => setTimeout(r, 350));

          // 若弹出“确定要重做吗？”确认对话框，自动点确定
          const confirmBtns = docs
            .flatMap(d => Array.from(d.querySelectorAll('[role="dialog"] button, [class*="modal"] button, [class*="dialog"] button, .el-message-box__btns button')))
            .filter(isVisible);
          for (const cb of confirmBtns) {
            const ct = (cb.innerText || '').trim();
            if (/^(确定|确认|是|OK|Confirm|Yes)$/i.test(ct)) {
              try { cb.click(); } catch (e) {}
              break;
            }
          }
          await new Promise(r => setTimeout(r, 500));
          return { clicked: true, label: (redoBtn.innerText || '').trim().slice(0, 30) };
        })();
        """
        return self.evaluate(js, await_promise=True) or {"clicked": False}
