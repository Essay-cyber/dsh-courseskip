# -*- coding: utf-8 -*-
"""
Windows 原生桌面端最小化后台刷课引擎（Win32 ctypes + PrintWindow + PostMessage）。

核心能力：
1. 枚举所有桌面窗口（包含已最小化的窗口）；
2. 最小化/遮挡状态下通过 `PrintWindow(PW_RENDERFULLCONTENT)` 离屏捕获画面；
   当目标窗口处于 `IsIconic`（最小化）时，自动采用“无感离屏恢复 + DWMWA_CLOAK 隐身 ->
   PrintWindow 捕获 -> 立即还原最小化”策略，不抢焦点、不黑屏；
3. 通过 `PostMessageW` 向窗口客户区发送后台鼠标点击与快捷键，无需占用用户实体鼠标。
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

# Win32 常量
PW_RENDERFULLCONTENT = 0x00000002
SW_SHOWNOACTIVATE = 4
SW_SHOWMINNOACTIVE = 7
SW_RESTORE = 9
DWMWA_CLOAK = 13

WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
MK_LBUTTON = 0x0001

BI_RGB = 0
DIB_RGB_COLORS = 0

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
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value.strip()
            if not title:
                return True
            if kw and kw not in title.lower():
                return True
            rect = wt.RECT()
            user32.GetWindowRect(hwnd, ctypes.byref(rect))
            width = max(0, rect.right - rect.left)
            height = max(0, rect.bottom - rect.top)
            minimized = bool(user32.IsIconic(hwnd))
            if not minimized and (width < 80 or height < 60):
                return True
            results.append(
                {
                    "hwnd": int(hwnd),
                    "title": title,
                    "minimized": minimized,
                    "width": width,
                    "height": height,
                }
            )
            return True

        user32.EnumWindows(enum_cb, 0)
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
            time.sleep(0.12)
            return fn(True)
        finally:
            user32.ShowWindow(self.hwnd, SW_SHOWMINNOACTIVE)
            self._set_cloak(self.hwnd, False)

    def capture_screenshot(self, out_path: str) -> Dict[str, Any]:
        """后台捕获原生桌面窗口画面（支持最小化与被遮挡状态）。"""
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
                # 若最小化刚恢复时窗口尚未重绘完成（全黑帧），多等 180ms 重试一次
                extrema = img.getextrema()
                is_all_black = all(hi == 0 for (_lo, hi) in extrema)
                if was_minimized and is_all_black:
                    time.sleep(0.18)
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

    def _window_to_client_xy(self, x: int, y: int) -> Tuple[int, int]:
        """将 PrintWindow 整窗截图坐标转换为 PostMessage 所需的客户区坐标。"""
        win_rect = wt.RECT()
        user32.GetWindowRect(self.hwnd, ctypes.byref(win_rect))
        pt = wt.POINT(0, 0)
        user32.ClientToScreen(self.hwnd, ctypes.byref(pt))
        dx = pt.x - win_rect.left
        dy = pt.y - win_rect.top
        return max(0, int(x) - dx), max(0, int(y) - dy)

    def click_client_point(self, x: int, y: int) -> bool:
        """向窗口坐标 (x, y) 发送后台鼠标左键点击（自动修正标题栏与边框偏移）。"""
        if not self.hwnd or not user32.IsWindow(self.hwnd):
            raise RuntimeError("目标桌面窗口无效")

        def _do_click(_was_min: bool) -> bool:
            cx, cy = self._window_to_client_xy(x, y)
            lparam = ((int(cy) & 0xFFFF) << 16) | (int(cx) & 0xFFFF)
            user32.PostMessageW(self.hwnd, WM_LBUTTONDOWN, MK_LBUTTON, lparam)
            time.sleep(0.05)
            user32.PostMessageW(self.hwnd, WM_LBUTTONUP, 0, lparam)
            return True

        return self._with_unminimized_silent(_do_click)

    def send_key(self, key_name: str) -> bool:
        """向目标窗口发送后台按键（如 Right / PageDown / Space）。"""
        if not self.hwnd or not user32.IsWindow(self.hwnd):
            raise RuntimeError("目标桌面窗口无效")
        vk = VK_MAP.get((key_name or "").strip().lower())
        if not vk:
            raise ValueError(f"不支持的快捷键名称: {key_name}")

        def _do_key(_was_min: bool) -> bool:
            user32.PostMessageW(self.hwnd, WM_KEYDOWN, vk, 0)
            time.sleep(0.04)
            user32.PostMessageW(self.hwnd, WM_KEYUP, vk, 0)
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
