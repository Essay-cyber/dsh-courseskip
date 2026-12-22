# -*- coding: utf-8 -*-
"""
Windows 原生桌面端最小化后台刷课引擎（Win32 ctypes + DPI 感知 + 子窗口穿透点击 + PrintWindow）。

核心能力：
1. 启动时自动声明 Per-Monitor-V2 High-DPI 感知，彻底消除 125%/150%/200% 缩放下的截屏裁剪与点击错位；
2. 过滤系统幽灵窗口（Overlay/输入体验/DWM Cloaked 隐藏窗）并按主窗面积排序，避免绑错同名影子窗口；
3. 最小化/遮挡状态下通过 `PrintWindow(PW_RENDERFULLCONTENT)` + `DWMWA_CLOAK` 无感离屏捕获画面；
4. 后台点击自动递归穿透至目标坐标处的真实最深层子窗口（兼容 Electron/WebView2/Qt/原生 Win32），
   并自动扣除标题栏与边框偏移；
5. 后台按键自动填充完整硬件扫描码 `lParam`（`MapVirtualKeyW`），同时投递至顶层窗口与内部渲染子窗口。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import time
from typing import Any, Dict, List, Optional, Tuple

user32 = ctypes.windll.user32
gdi32 = ctypes.windll.gdi32
dwmapi = ctypes.windll.dwmapi

# 声明进程为 Per-Monitor-V2 DPI 感知，确保 GetWindowRect 与 PrintWindow 像素 1:1 对齐
try:
    user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
except Exception:
    try:
        user32.SetProcessDPIAware()
    except Exception:
        pass

# Win32 常量
PW_RENDERFULLCONTENT = 0x00000002
SW_SHOWNOACTIVATE = 4
SW_SHOWMINNOACTIVE = 7
DWMWA_CLOAK = 13
DWMWA_CLOAKED = 14

WM_ACTIVATE = 0x0006
WA_ACTIVE = 1
WM_SETFOCUS = 0x0007
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
MK_LBUTTON = 0x0001

CWP_SKIPINVISIBLE = 0x0001
CWP_SKIPDISABLED = 0x0002
CWP_SKIPTRANSPARENT = 0x0004

BI_RGB = 0
DIB_RGB_COLORS = 0

IGNORED_TITLES = {
    "program manager",
    "windows 输入体验",
    "windows input experience",
    "nvidia geforce overlay",
    "default ime",
    "msctfime ui",
    "dsh-courseskip 调试悬浮窗",
}

VK_MAP = {
    "right": 0x27,
    "left": 0x25,
    "up": 0x26,
    "down": 0x28,
    "pagedown": 0x22,
    "pageup": 0x21,
    "space": 0x20,
    "return": 0x0D,
    "enter": 0x0D,
    "tab": 0x09,
    "escape": 0x1B,
    "esc": 0x1B,
    "n": 0x4E,
}


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wt.DWORD),
        ("biWidth", wt.LONG),
        ("biHeight", wt.LONG),
        ("biPlanes", wt.WORD),
        ("biBitCount", wt.WORD),
        ("biCompression", wt.DWORD),
        ("biSizeImage", wt.DWORD),
        ("biXPelsPerMeter", wt.LONG),
        ("biYPelsPerMeter", wt.LONG),
        ("biClrUsed", wt.DWORD),
        ("biClrImportant", wt.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", BITMAPINFOHEADER),
        ("bmiColors", wt.DWORD * 3),
    ]


def _is_dwm_cloaked(hwnd: int) -> bool:
    cloaked = ctypes.c_int(0)
    try:
        hr = dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
        if hr == 0 and cloaked.value != 0:
            return True
    except Exception:
        pass
    return False


def _get_class_name(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(256)
    n = user32.GetClassNameW(hwnd, buf, 256)
    return buf.value[:n] if n > 0 else ""


class Win32DesktopBackend:
    """Windows 原生桌面程序后台控制与最小化截图后端。"""

    def __init__(self) -> None:
        self.hwnd: int = 0
        self.window_title: str = ""

    @staticmethod
    def list_windows(keyword: str = "") -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        kw = (keyword or "").strip().lower()

        @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        def enum_cb(hwnd: int, _lparam: int) -> bool:
            if not user32.IsWindowVisible(hwnd):
                return True
            minimized = bool(user32.IsIconic(hwnd))
            # 过滤系统 DWM 隐身的 UWP 后台挂起窗口（但保留用户主动最小化的窗口）
            if not minimized and _is_dwm_cloaked(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()
            if not title or title.lower() in IGNORED_TITLES:
                return True
            if kw and kw not in title.lower():
                return True
            rect = wt.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            width = max(0, rect.right - rect.left)
            height = max(0, rect.bottom - rect.top)
            if not minimized and (width < 120 or height < 80):
                return True
            results.append(
                {
                    "hwnd": int(hwnd),
                    "title": title,
                    "class_name": _get_class_name(hwnd),
                    "minimized": minimized,
                    "width": width,
                    "height": height,
                }
            )
            return True

        user32.EnumWindows(enum_cb, 0)
        # 优先按窗口面积从大到小排序，确保同名多窗口时优先选中主界面窗口
        results.sort(key=lambda w: (w["width"] * w["height"], not w["minimized"]), reverse=True)
        return results

    def attach(self, hwnd: int = 0, title_keyword: str = "") -> Dict[str, Any]:
        if hwnd and user32.IsWindow(int(hwnd)):
            self.hwnd = int(hwnd)
            self.window_title = self._get_title(self.hwnd)
            return {"hwnd": self.hwnd, "title": self.window_title, "minimized": bool(user32.IsIconic(self.hwnd))}

        wins = self.list_windows(title_keyword)
        if not wins:
            raise RuntimeError(f"未找到匹配的原生桌面窗口（关键字: {title_keyword or '任意'}）")
        chosen = wins[0]
        self.hwnd = int(chosen["hwnd"])
        self.window_title = chosen["title"]
        return chosen

    @staticmethod
    def _get_title(hwnd: int) -> str:
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value.strip()

    @staticmethod
    def _set_cloak(hwnd: int, cloak: bool) -> None:
        val = ctypes.c_int(1 if cloak else 0)
        try:
            dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_CLOAK, ctypes.byref(val), ctypes.sizeof(val))
        except Exception:
            pass

    def _with_unminimized_silent(self, fn):
        """
        如果目标窗口处于最小化状态，使用 DWMWA_CLOAK + SW_SHOWNOACTIVATE 无感恢复渲染，
        执行回调后立即恢复最小化并取消隐身，全程不抢占用户前台焦点。
        """
        if not self.hwnd or not user32.IsWindow(self.hwnd):
            raise RuntimeError("目标桌面窗口已关闭或无效")
        was_minimized = bool(user32.IsIconic(self.hwnd))
        if not was_minimized:
            return fn(False)

        self._set_cloak(self.hwnd, True)
        try:
            user32.ShowWindow(self.hwnd, SW_SHOWNOACTIVATE)
            time.sleep(0.15)
            return fn(True)
        finally:
            user32.ShowWindow(self.hwnd, SW_SHOWMINNOACTIVE)
            self._set_cloak(self.hwnd, False)

    def _find_render_children(self) -> List[int]:
        """查找内部渲染子窗口（如 Chromium/Electron/WebView2 的 Chrome_RenderWidgetHostHWND）。"""
        children: List[int] = []
        priority: List[int] = []

        @ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
        def cb(ch: int, _lp: int) -> bool:
            if not user32.IsWindowVisible(ch):
                return True
            cls = _get_class_name(ch)
            if "RenderWidgetHost" in cls or "WebView" in cls or "Qt" in cls or "DirectUI" in cls:
                priority.append(int(ch))
            else:
                children.append(int(ch))
            return True

        user32.EnumChildWindows(self.hwnd, cb, 0)
        return priority + children[:4]

    def _resolve_deepest_child_at_window_xy(self, x: int, y: int) -> Tuple[int, int, int]:
        """
        将相对于整窗截图左上角 (x, y) 的坐标，递归穿透到最深层可见子窗口，
        返回 (target_hwnd, local_client_x, local_client_y)。
        """
        win_rect = wt.RECT()
        user32.GetWindowRect(self.hwnd, ctypes.byref(win_rect))
        screen_x = win_rect.left + int(x)
        screen_y = win_rect.top + int(y)

        cur_hwnd = self.hwnd
        for _ in range(8):
            pt = wt.POINT(screen_x, screen_y)
            user32.ScreenToClient(cur_hwnd, ctypes.byref(pt))
            child = user32.ChildWindowFromPointEx(
                cur_hwnd,
                pt,
                CWP_SKIPINVISIBLE | CWP_SKIPDISABLED | CWP_SKIPTRANSPARENT,
            )
            if not child or int(child) == int(cur_hwnd):
                break
            cur_hwnd = int(child)

        final_pt = wt.POINT(screen_x, screen_y)
        user32.ScreenToClient(cur_hwnd, ctypes.byref(final_pt))
        return cur_hwnd, max(0, int(final_pt.x)), max(0, int(final_pt.y))

    def capture_screenshot(self, out_path: str) -> Dict[str, Any]:
        """后台捕获原生桌面窗口画面（支持高 DPI、最小化与被遮挡状态）。"""
        from PIL import Image

        def _do_capture(was_minimized: bool) -> Dict[str, Any]:
            rect = wt.RECT()
            user32.GetWindowRect(self.hwnd, ctypes.byref(rect))
            width = max(1, rect.right - rect.left)
            height = max(1, rect.bottom - rect.top)

            hdc_window = user32.GetWindowDC(self.hwnd)
            if not hdc_window:
                raise RuntimeError("GetWindowDC 失败")
            hdc_mem = gdi32.CreateCompatibleDC(hdc_window)
            hbmp = gdi32.CreateCompatibleBitmap(hdc_window, width, height)
            old_obj = gdi32.SelectObject(hdc_mem, hbmp)

            try:
                ok = user32.PrintWindow(self.hwnd, hdc_mem, PW_RENDERFULLCONTENT)
                if not ok:
                    ok = user32.PrintWindow(self.hwnd, hdc_mem, 0)
                if not ok:
                    raise RuntimeError("PrintWindow 捕获失败")

                bmi = BITMAPINFO()
                bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
                bmi.bmiHeader.biWidth = width
                bmi.bmiHeader.biHeight = -height  # top-down DIB
                bmi.bmiHeader.biPlanes = 1
                bmi.bmiHeader.biBitCount = 32
                bmi.bmiHeader.biCompression = BI_RGB

                buf_size = width * height * 4
                buf = ctypes.create_string_buffer(buf_size)
                lines = gdi32.GetDIBits(hdc_mem, hbmp, 0, height, buf, ctypes.byref(bmi), DIB_RGB_COLORS)
                if lines == 0:
                    raise RuntimeError("GetDIBits 读取位图像素失败")

                img = Image.frombuffer("RGBA", (width, height), buf, "raw", "BGRA", 0, 1).convert("RGB")
                extrema = img.getextrema()
                is_all_black = all(hi == 0 for (_lo, hi) in extrema)
                if was_minimized and is_all_black:
                    time.sleep(0.22)
                    user32.PrintWindow(self.hwnd, hdc_mem, PW_RENDERFULLCONTENT)
                    gdi32.GetDIBits(hdc_mem, hbmp, 0, height, buf, ctypes.byref(bmi), DIB_RGB_COLORS)
                    img = Image.frombuffer("RGBA", (width, height), buf, "raw", "BGRA", 0, 1).convert("RGB")

                os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
                img.save(out_path, format="PNG")
                return {
                    "path": out_path,
                    "width": width,
                    "height": height,
                    "was_minimized": was_minimized,
                }
            finally:
                gdi32.SelectObject(hdc_mem, old_obj)
                gdi32.DeleteObject(hbmp)
                gdi32.DeleteDC(hdc_mem)
                user32.ReleaseDC(self.hwnd, hdc_window)

        return self._with_unminimized_silent(_do_capture)

    def click_client_point(self, x: int, y: int) -> bool:
        """
        向窗口截图坐标 (x, y) 发送后台鼠标左键点击：
        自动穿透至最深层可见子窗口（兼容 Electron/WebView2/Qt/Win32）并先发 WM_MOUSEMOVE。
        """
        if not self.hwnd or not user32.IsWindow(self.hwnd):
            raise RuntimeError("目标桌面窗口无效")

        def _do_click(_was_min: bool) -> bool:
            target_hwnd, cx, cy = self._resolve_deepest_child_at_window_xy(x, y)
            lparam = ((int(cy) & 0xFFFF) << 16) | (int(cx) & 0xFFFF)
            user32.PostMessageW(target_hwnd, WM_ACTIVATE, WA_ACTIVE, 0)
            user32.PostMessageW(target_hwnd, WM_MOUSEMOVE, 0, lparam)
            time.sleep(0.03)
            user32.PostMessageW(target_hwnd, WM_LBUTTONDOWN, MK_LBUTTON, lparam)
            time.sleep(0.05)
            user32.PostMessageW(target_hwnd, WM_LBUTTONUP, 0, lparam)
            return True

        return self._with_unminimized_silent(_do_click)

    def send_key(self, key_name: str) -> bool:
        """向目标窗口及其渲染子窗口发送带完整硬件扫描码的后台按键。"""
        if not self.hwnd or not user32.IsWindow(self.hwnd):
            raise RuntimeError("目标桌面窗口无效")
        vk = VK_MAP.get((key_name or "").strip().lower())
        if not vk:
            raise ValueError(f"不支持的快捷键名称: {key_name}")

        scan = int(user32.MapVirtualKeyW(vk, 0)) & 0xFF
        is_extended = vk in (0x21, 0x22, 0x25, 0x26, 0x27, 0x28)
        ext_bit = (1 << 24) if is_extended else 0
        lparam_down = 1 | (scan << 16) | ext_bit
        lparam_up = 1 | (scan << 16) | ext_bit | (1 << 30) | (1 << 31)

        def _do_key(_was_min: bool) -> bool:
            targets = self._find_render_children()
            if self.hwnd not in targets:
                targets.insert(0, self.hwnd)
            for th in targets[:3]:
                user32.PostMessageW(th, WM_SETFOCUS, 0, 0)
                user32.PostMessageW(th, WM_KEYDOWN, vk, lparam_down)
                time.sleep(0.04)
                user32.PostMessageW(th, WM_KEYUP, vk, lparam_up)
            return True

        return self._with_unminimized_silent(_do_key)

    def next_video(
        self,
        next_point: Optional[Tuple[int, int]] = None,
        next_shortcut: str = "",
    ) -> Dict[str, Any]:
        """在原生桌面端切换到下一个视频（支持坐标点击或快捷键）。"""
        if next_point and len(next_point) == 2:
            self.click_client_point(int(next_point[0]), int(next_point[1]))
            return {"clicked": True, "via": f"point({next_point[0]},{next_point[1]})"}
        shortcut = (next_shortcut or "PageDown").strip()
        self.send_key(shortcut)
        return {"clicked": True, "via": f"shortcut({shortcut})"}
