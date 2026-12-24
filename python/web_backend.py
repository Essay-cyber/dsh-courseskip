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
        self._keepalive_script_registered: bool = False
        self._keepalive_active: bool = True
        self._force_mute: bool = False
        self._mute_script_id: Optional[str] = None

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
        """通过 CDP Input.dispatchMouseEvent 发送真实硬件级鼠标点击，用于 DOM .click() 失效时的强力兜底。"""
        try:
            cx, cy = float(x), float(y)
            if cx <= 0 or cy <= 0:
                return False
            self.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": cx, "y": cy, "button": "none"})
            self.send("Input.dispatchMouseEvent", {"type": "mousePressed", "x": cx, "y": cy, "button": "left", "clickCount": 1})
            self.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": cx, "y": cy, "button": "left", "clickCount": 1})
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
          }} else {{
            quiz = {{ detected: false }};
          }}

          // 仅在确认未弹出习题时，才自动拉起意外暂停的视频，避免随堂测验弹窗被强行播放覆盖
          if (!quiz.detected && mainVideo && mainVideo.paused && !mainVideo.ended && !mainNearEnd && videoInfo.duration > 0) {{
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

          // 检测需要语音输入/口语录音评测的任务页（如 U 校园口语跟读/录音题，排除普通视频与听力播放控件）
          let speechTask = {{ detected: false, reason: '' }};
          if (!videoPlaying) {{
            const speechBtnPattern = /(开始录音|点击录音|重新录音|停止录音|按住说话|语音输入|语音评测|口语评测|口语练习|开始跟读|点击跟读|开始朗读|录制音频|Start\\s*Recording|Click\\s*to\\s*Record|Hold\\s*to\\s*Speak)/i;
            const speechCandidates = docs.flatMap(d => Array.from(d.querySelectorAll(
              'button, [role="button"], a, span, div, [class*="record"], [class*="mic"], [class*="speech"], [class*="oral"], [class*="speaking"]'
            ))).filter(el => {{
              if (!isVisible(el)) return false;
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
            speech_task: speechTask,
            has_unfinished_hint: hasUnfinishedHint,
          }};
        }})();
        """
        return self.evaluate(js) or {}

    def capture_screenshot(self, out_path: str) -> Dict[str, Any]:
        """通过 CDP 后台抓取当前标签页画面（含最小化/后台标签页防超时重试），自动压缩为 <=1280px JPEG。"""
        params = {"format": "jpeg", "quality": 78, "fromSurface": True, "optimizeForSpeed": True}
        try:
            res = self.send("Page.captureScreenshot", params)
        except Exception:
            # 最小化或非激活标签页可能不产出 Compositor 帧导致超时：尝试激活标签页上下文并降级重试一次
            try:
                self.send("Page.bringToFront")
            except Exception:
                pass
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
            // 防止 <a target="_blank"> 切集时弹出多余新标签页，强制在当前页内跳转
            const anchor = el.tagName === 'A' ? el : (el.closest ? el.closest('a') : null);
            if (anchor && String(anchor.getAttribute('target') || '').toLowerCase() === '_blank') {{
              try {{ anchor.setAttribute('target', '_self'); }} catch (e) {{}}
            }}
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

              if (activeIdx >= 0 && activeIdx + 1 < leaves.length) {{
                const r = tryClick(leaves[activeIdx + 1], 'sidebar_flat_next');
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

          const rawOptionNodes = docs.flatMap(d => Array.from(d.querySelectorAll(
            'label, li, .option, [class*="option"], [class*="Option"], [class*="choice"], [class*="Choice"]'
          ))).filter(isVisible);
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

          const submitKeywords = ['提交答案', '核对答案', '提交', '确定', '确认', '交卷', '继续播放', '下一题', 'Submit', 'Check', 'OK'];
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
