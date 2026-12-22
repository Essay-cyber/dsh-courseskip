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
import socket
import struct
import threading
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional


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

    @staticmethod
    def list_tabs(cdp_port: int = 9222, keyword: str = "") -> List[Dict[str, Any]]:
        url = f"http://127.0.0.1:{int(cdp_port)}/json/list"
        try:
            with urllib.request.urlopen(url, timeout=2.5) as resp:
                raw = json.loads(resp.read().decode("utf-8", errors="replace"))
        except Exception:
            return []
        tabs: List[Dict[str, Any]] = []
        kw = (keyword or "").strip().lower()
        for item in raw:
            if item.get("type") != "page":
                continue
            ws_url = item.get("webSocketDebuggerUrl")
            if not ws_url:
                continue
            title = str(item.get("title") or "")
            page_url = str(item.get("url") or "")
            if kw and kw not in title.lower() and kw not in page_url.lower():
                continue
            tabs.append(
                {
                    "id": item.get("id", ""),
                    "title": title,
                    "url": page_url,
                    "ws_url": ws_url,
                }
            )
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
            self._send_raw("Page.enable")
            self._send_raw("Runtime.enable")
            self.enable_background_keepalive()
            return chosen

    def reconnect(self) -> Dict[str, Any]:
        return self.connect(tab_id=self._last_tab_id, title_keyword=self._last_keyword)

    def disconnect(self) -> None:
        with self._ws_lock:
            if self.ws is not None:
                self.ws.close()
                self.ws = None

    def _send_raw(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if self.ws is None:
            raise RuntimeError("尚未连接网页端 CDP 标签页")
        self._cmd_id += 1
        cid = self._cmd_id
        self.ws.send_text(json.dumps({"id": cid, "method": method, "params": params or {}}))
        while True:
            raw = self.ws.recv_text()
            msg = json.loads(raw)
            if msg.get("id") == cid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method} 失败: {msg['error']}")
                return msg.get("result", {})

    def send(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """线程安全的 CDP 请求，遇到断线/超时自动尝试重连一次。"""
        with self._ws_lock:
            if self.ws is None and (self._last_tab_id or self._last_keyword or self.target):
                self.reconnect()
            try:
                return self._send_raw(method, params)
            except (ConnectionError, OSError, TimeoutError, socket.timeout):
                # 自动重连一次
                self.reconnect()
                return self._send_raw(method, params)

    def evaluate(self, expression: str, await_promise: bool = True) -> Any:
        res = self.send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
        )
        if "exceptionDetails" in res:
            desc = res["exceptionDetails"].get("text", "JS execution error")
            raise RuntimeError(f"页面脚本异常: {desc}")
        return res.get("result", {}).get("value")

    def enable_background_keepalive(self) -> None:
        """在浏览器窗口最小化时保持页面可见性状态与视频播放不被挂起。"""
        js = r"""
        (() => {
          try {
            if (!window.__dshCourseSkipKeepalive) {
              window.__dshCourseSkipKeepalive = true;
              Object.defineProperty(document, 'hidden', { get: () => false, configurable: true });
              Object.defineProperty(document, 'visibilityState', { get: () => 'visible', configurable: true });
              document.addEventListener('visibilitychange', (e) => {
                e.stopImmediatePropagation();
              }, true);
              window.addEventListener('blur', (e) => {
                e.stopImmediatePropagation();
              }, true);
            }
            return true;
          } catch (e) {
            return false;
          }
        })();
        """
        try:
            self.evaluate(js)
        except Exception:
            pass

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

    def probe_state(self, auto_mute: bool = False) -> Dict[str, Any]:
        """探测网页当前视频播放状态（支持同源 iframe 与自动静音）、小节标题以及是否出现习题。"""
        mute_flag = "true" if auto_mute else "false"
        js = f"""
        (() => {{
          const autoMute = {mute_flag};
          const collectDocs = (root, out = []) => {{
            if (!root || out.includes(root)) return out;
            out.push(root);
            for (const f of Array.from(root.querySelectorAll('iframe'))) {{
              try {{ if (f.contentDocument) collectDocs(f.contentDocument, out); }} catch (e) {{}}
            }}
            return out;
          }};
          const docs = collectDocs(document);
          const videos = docs.flatMap(d => Array.from(d.querySelectorAll('video'))).filter(v => {{
            const rect = v.getBoundingClientRect();
            return (rect.width > 50 && rect.height > 50) || v.readyState > 0 || v.currentSrc;
          }});
          let videoInfo = null;
          if (videos.length > 0) {{
            if (autoMute) {{
              for (const vid of videos) {{
                try {{ if (!vid.muted) vid.muted = true; }} catch (e) {{}}
              }}
            }}
            const v = videos.sort((a, b) => (b.duration || 0) - (a.duration || 0))[0];
            const duration = Number.isFinite(v.duration) ? v.duration : 0;
            const currentTime = Number.isFinite(v.currentTime) ? v.currentTime : 0;
            const nearEnd = duration > 0 && currentTime >= duration - 1.2;
            if (v.paused && !v.ended && !nearEnd && duration > 0) {{
              try {{
                const p = v.play();
                if (p && typeof p.catch === 'function') {{
                  p.catch(() => {{
                    v.muted = true;
                    v.play().catch(() => {{}});
                  }});
                }}
              }} catch (e) {{}}
            }}
            videoInfo = {{
              found: true,
              duration: duration,
              currentTime: currentTime,
              remaining: Math.max(0, duration - currentTime),
              paused: Boolean(v.paused),
              ended: Boolean(v.ended || nearEnd),
              src: v.currentSrc || v.src || '',
            }};
          }} else {{
            videoInfo = {{ found: false, duration: 0, currentTime: 0, remaining: 0, paused: false, ended: false, src: '' }};
          }}

          const isVisible = (el) => {{
            if (!el) return false;
            const win = (el.ownerDocument && el.ownerDocument.defaultView) || window;
            const style = win.getComputedStyle(el);
            if (style.display === 'none' || style.visibility === 'hidden' || Number(style.opacity) === 0) return false;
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

          // 跨同源 iframe 检测可见习题（视频播放中严格排除讲稿/知识导引/讨论区误判）
          const isDiscussionOrGuide = (el) => {{
            const cls = (typeof el.className === 'string' ? el.className : ((el.getAttribute && el.getAttribute('class')) || '')).toLowerCase();
            if (/comment|discuss|guide|transcript|caption|subtitle|outline|catalog|sidebar|menu/.test(cls)) return true;
            return false;
          }};
          const inputs = docs.flatMap(d => Array.from(d.querySelectorAll('input[type="radio"], input[type="checkbox"]'))).filter(el => {{
            if (!isVisible(el)) return false;
            let p = el.parentElement;
            while (p && p !== el.ownerDocument.body) {{
              if (isDiscussionOrGuide(p)) return false;
              p = p.parentElement;
            }}
            return true;
          }});
          const videoPlaying = Boolean(videoInfo && videoInfo.found && !videoInfo.paused && !videoInfo.ended);
          const quizContainers = docs.flatMap(d => Array.from(d.querySelectorAll(
            '.quiz, .question, .exam, [class*="quiz"], [class*="Question"], [class*="TiMu"], [role="dialog"], [class*="modal"], [class*="popup"]'
          ))).filter(el => {{
            if (!isVisible(el) || isDiscussionOrGuide(el)) return false;
            const hasOptionInput = Boolean(el.querySelector('input[type="radio"], input[type="checkbox"]'));
            if (videoPlaying && !hasOptionInput) {{
              const btnTxt = Array.from(el.querySelectorAll('button, [role="button"]')).map(b => (b.innerText || '').trim()).join(' ');
              if (!/(提交|作答|确定|继续播放)/.test(btnTxt)) return false;
            }}
            const txt = (el.innerText || '').trim();
            return txt.length >= 8 && (hasOptionInput || /[A-D][\\.、]\\s*\\S/.test(txt));
          }});

          let quiz = null;
          if (inputs.length >= 2 || quizContainers.length > 0) {{
            const root = quizContainers[0] || (inputs[0] && inputs[0].ownerDocument.body) || document.body;
            const options = [];
            const labels = Array.from(root.querySelectorAll('label, li, .option, [class*="option"], [class*="Option"]')).filter(isVisible);
            for (const lb of labels.slice(0, 12)) {{
              const t = (lb.innerText || '').trim().replace(/\\s+/g, ' ');
              if (t && t.length <= 200) options.push(t);
            }}
            quiz = {{
              detected: true,
              text_preview: (root.innerText || '').trim().slice(0, 800),
              option_count: inputs.length || options.length,
              options: options.slice(0, 10),
            }};
          }} else {{
            quiz = {{ detected: false }};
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
            quiz: quiz,
            has_unfinished_hint: hasUnfinishedHint,
          }};
        }})();
        """
        return self.evaluate(js) or {}

    def capture_screenshot(self, out_path: str) -> Dict[str, Any]:
        """通过 CDP 后台抓取当前标签页画面（最小化同样有效）。"""
        res = self.send("Page.captureScreenshot", {"format": "png", "fromSurface": True})
        b64 = res.get("data", "")
        if not b64:
            raise RuntimeError("CDP Page.captureScreenshot 未返回图像数据")
        raw = base64.b64decode(b64)
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        with open(out_path, "wb") as f:
            f.write(raw)
        width, height = 0, 0
        try:
            from PIL import Image
            with Image.open(out_path) as im:
                width, height = im.size
        except Exception:
            pass
        return {
            "path": out_path,
            "width": width,
            "height": height,
            "was_minimized": False,
        }

    def click_next_video(self, custom_selector: str = "") -> Dict[str, Any]:
        """
        智能切换下一集（按优先级依次尝试 4 种策略，支持雨课堂/超星/智慧树跨章节目录）：
        1. 用户自定义 CSS 选择器；
        2. 顶部/右侧“下一节 / `>` 翻页箭头”按钮；
        3. 左侧课程目录树扁平遍历（自动跨章节定位当前高亮项的下一个学习单元）；
        4. 通用文字关键词匹配按钮。
        """
        sel_json = json.dumps(custom_selector or "")
        js = f"""
        (() => {{
          const customSel = {sel_json};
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
          const tryClick = (el, via) => {{
            if (!isVisible(el) || isDisabled(el)) return null;
            el.scrollIntoView({{ block: 'center', inline: 'center' }});
            el.click();
            return {{ clicked: true, via, text: (el.innerText || el.title || '').trim().replace(/\\s+/g, ' ').slice(0, 60) }};
          }};

          // 策略 1：自定义选择器
          if (customSel) {{
            const el = document.querySelector(customSel);
            const r = tryClick(el, 'custom_selector');
            if (r) return r;
          }}

          // 策略 2：雨课堂/常见网课顶部或角落的 `>` 翻页箭头按钮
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
            '[aria-label*="下一"]',
          ];
          for (const sel of arrowSelectors) {{
            const nodes = Array.from(document.querySelectorAll(sel));
            for (const node of nodes) {{
              const rect = node.getBoundingClientRect();
              // 避免点到左侧目录的折叠箭头：优先右侧主内容区（x > 240）
              if (rect.left > 240 && rect.top < 260) {{
                const target = node.closest('button, a, span, div') || node;
                const r = tryClick(target, 'top_next_arrow:' + sel);
                if (r) return r;
              }}
            }}
          }}

          // 策略 2.5：雨课堂顶部右侧紧邻“详情/完成度”的一对 < > 翻页图标按钮（严格父子去重，绝不误点左箭头）
          const rawIcons = Array.from(document.querySelectorAll('button, span, i, svg, a')).filter(el => {{
            if (!isVisible(el)) return false;
            const rect = el.getBoundingClientRect();
            if (rect.top < 40 || rect.top > 220 || rect.left < window.innerWidth * 0.72) return false;
            if (rect.width > 48 || rect.height > 48 || rect.width < 10 || rect.height < 10) return false;
            const txt = (el.innerText || '').trim();
            return txt === '' || txt === '>' || txt === '›' || txt === '❯' || txt === '<' || txt === '‹';
          }});
          // 父子嵌套去重：只保留最外层图标容器，避免 <span><svg> 自配成对
          const topRightIcons = rawIcons.filter(el => !rawIcons.some(other => other !== el && other.contains(el)));
          if (topRightIcons.length >= 2) {{
            topRightIcons.sort((a, b) => a.getBoundingClientRect().left - b.getBoundingClientRect().left);
            for (let i = topRightIcons.length - 1; i >= 1; i--) {{
              const rightBtn = topRightIcons[i];
              const leftBtn = topRightIcons[i - 1];
              const r1 = leftBtn.getBoundingClientRect();
              const r2 = rightBtn.getBoundingClientRect();
              // 必须水平相邻且不重叠
              if (Math.abs(r1.top - r2.top) < 12 && r2.left >= r1.right - 2 && (r2.left - r1.right) < 48) {{
                const target = rightBtn.closest('button, a, span') || rightBtn;
                // 若最右侧的 > 按钮已禁用，直接停止本策略，绝不继续往左误点 < 按钮
                if (isDisabled(target)) break;
                const r = tryClick(target, 'top_right_pager_pair');
                if (r) return r;
                break;
              }}
            }}
          }}

          // 策略 3：左侧课程目录扁平遍历（完美支持跨章节！）
          const leafCandidates = Array.from(document.querySelectorAll(
            '[class*="leaf"], [class*="unit"], [class*="catalog"] li, [class*="menu"] li, aside [class*="item"], nav [class*="item"]'
          )).filter(el => {{
            if (!isVisible(el)) return false;
            const rect = el.getBoundingClientRect();
            if (rect.left > 380 || rect.height < 22 || rect.height > 90) return false;
            const txt = (el.innerText || '').trim();
            if (!txt || txt.length > 120) return false;
            // 仅保留学习单元项（如含 视频/作业/图文/讨论/测验/课堂 或本身是叶子节点）
            return /^(视频|作业|测验|图文|课堂|讨论|习题)/.test(txt) || !el.querySelector('ul, ol');
          }});

          // 去重（去掉父子嵌套中的外层容器）
          const leaves = leafCandidates.filter(el => !leafCandidates.some(other => other !== el && el.contains(other)));
          if (leaves.length >= 2) {{
            let activeIdx = leaves.findIndex(el => {{
              const cls = getCls(el);
              const bg = window.getComputedStyle(el).backgroundColor || '';
              return /active|selected|current|playing|checked/i.test(cls)
                || el.getAttribute('aria-current') === 'true'
                || /rgb\\(\\s*(2[0-9]|3[0-9]|4[0-9]|5[0-9]|6[0-9])\\s*,\\s*(10[0-9]|11[0-9]|12[0-9]|13[0-9]|14[0-9])\\s*,\\s*(2[0-5][0-9])/.test(bg);
            }});
            if (activeIdx >= 0 && activeIdx + 1 < leaves.length) {{
              const r = tryClick(leaves[activeIdx + 1], 'sidebar_flat_next');
              if (r) return r;
            }}
          }}

          // 策略 4：通用“下一节/下一集/Next”文字按钮
          const keywords = ['下一节', '下一集', '下一讲', '下一章', '下一个', '继续学习', '下节', 'Next'];
          const btns = Array.from(document.querySelectorAll('button, a, [role="button"], .next, [class*="next"], [class*="Next"]'));
          for (const el of btns) {{
            const txt = ((el.innerText || '') + ' ' + (el.title || '') + ' ' + (el.getAttribute('aria-label') || '')).trim();
            if (keywords.some(k => txt.includes(k))) {{
              const r = tryClick(el, 'keyword_match');
              if (r) return r;
            }}
          }}

          // 策略 5：同级下一个元素兜底
          const active = document.querySelector('.active, .current, .selected, [class*="active"], [class*="playing"]');
          if (active && active.nextElementSibling) {{
            const r = tryClick(active.nextElementSibling, 'active_next_sibling');
            if (r) return r;
          }}

          return {{ clicked: false, reason: '未找到可点击的下一节按钮或下一章节目录项' }};
        }})();
        """
        return self.evaluate(js) or {"clicked": False, "reason": "evaluate 返回空"}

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
            if (s.display === 'none' || s.visibility === 'hidden') return false;
            const r = el.getBoundingClientRect();
            return r.width > 2 && r.height > 2;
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

          const rawOptionNodes = docs.flatMap(d => Array.from(d.querySelectorAll('label, li, .option, [class*="option"], [class*="Option"]'))).filter(isVisible);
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
                : (txt.includes(w) || sameJudgeMeaning(w, txt));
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
              const inputs = docs.flatMap(d => Array.from(d.querySelectorAll('input[type="radio"], input[type="checkbox"]'))).filter(isVisible);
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
              .filter(el => isVisible(el) && !el.disabled && !el.readOnly && !isNonQuizInput(el));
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

          const submitKeywords = ['提交', '确定', '确认', '交卷', '继续播放', '下一题', 'Submit', 'OK'];
          const btns = docs.flatMap(d => Array.from(d.querySelectorAll('button, input[type="submit"], a, [role="button"]'))).filter(el => {{
            if (!isVisible(el)) return false;
            if (el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
            const cls = typeof el.className === 'string' ? el.className : ((el.getAttribute && el.getAttribute('class')) || '');
            return !/disabled|is-disabled/i.test(cls);
          }});
          let submitted = false;
          let submitLabel = '';
          for (const btn of btns) {{
            const t = ((btn.innerText || btn.value || '') + ' ' + (btn.title || '')).trim();
            if (submitKeywords.some(k => t.includes(k))) {{
              btn.click();
              submitted = true;
              submitLabel = t.slice(0, 30);
              break;
            }}
          }}

          return {{
            ok: clickedOptions.length > 0 || filledCount > 0 || submitted,
            clicked_options: clickedOptions,
            filled_count: filledCount,
            submitted: submitted,
            submit_label: submitLabel,
          }};
        }})();
        """
        return self.evaluate(js, await_promise=True) or {"ok": False, "clicked_options": [], "submitted": False}
