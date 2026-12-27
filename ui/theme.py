"""Anthropic / Claude 品牌风格视觉系统（暖象牙浅色 + 暖炭黑深色双主题）、Windows 系统深色跟随、纯无衬线字体体系与高分屏 DPI 适配引擎。

设计规范严格遵循 `anthropic-brand-style` 官方 Token 与用户无衬线字体指令：
1. 双主题配色系统（拒绝纯黑 `#000000` 与冷蓝灰，全部基于 21 级暖石板色阶 `--color-slate-*`）：
   - 浅色模式 (`PALETTE_LIGHT`)：暖象牙工作区底色 `#F0EEE6` + 象牙白卡片 `#FAF9F5` + 纯白绘图/终端纸面 `#FFFFFF`
     + 细发丝边框 `#D1CFC5` + 暖炭黑正文 `#141413` / `#3D3D3A` / `#5E5D59`；
   - 深色模式 (`PALETTE_DARK`)：暖炭黑工作区底色 `#141413` (`--color-slate-950`) + 顶栏 `#1A1918` (`--color-slate-900`)
     + 暖暗石板卡片 `#1F1E1D` (`--color-slate-850`) + 黑曜石绘图区 `#161615` + 细发丝边框 `#3D3D3A` (`--color-slate-700`)
     + 象牙白正文 `#FAF9F5` / `#D1CFC5` / `#9C9A92`；
   - 强调色克制统一：陶土主色 Clay `#D97757`、橄榄成功色 Olive `#788C5D`、
     晴空辅色 Sky `#6A9BCC`、燕麦告警面 Oat、错误红 Error、无花果色 Fig。
2. Windows 深色模式自动探测与实时跟随：
   - 读取注册表 `HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Themes\\Personalize\\AppsUseLightTheme`；
   - 调用 `dwmapi.DwmSetWindowAttribute` 同步 Windows 10/11 原生沉浸式深色标题栏；
   - `THEME` 支持原地热更新 (`set_theme_palette`)，配合组件树 `refresh_theme()` 实现零闪烁、零残留色块在线切换。
3. 字体体系（100% 无衬线体）：
   - 标题 / 卡片头 / 强调按钮 / KPI 读数：`Noto Sans SC Medium`（字重 500，绝不叠加 bold）
   - 正文 / 控件 / 终端收发 / HEX / 刻度：`Noto Sans SC`（字重 400）
   - 纯英文徽标 / 眉标：`Poppins Medium`（字重 500）
   - 跨机回退：`Microsoft YaHei UI` / `Arial`
4. 高分辨率与高缩放适配（100% / 125% / 150% / 175% / 200% / 250%）：
   - 启用 Per-Monitor V2 DPI 感知，精确读取窗口所在显示器物理 DPI 并同步 `tk scaling = dpi / 72.0`；
   - 字号使用正磅值（由 Tk 自动随 DPI 缩放，杜绝二次放大），所有像素间距/控件尺寸统一经 `dp()` 按比例缩放；
   - 查询 Windows 去除任务栏后的真实工作区 (`rcWork` / `SPI_GETWORKAREA`) 计算自适应主窗体尺寸。
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
import os
from pathlib import Path
import sys
import tkinter as tk
from tkinter import font as tkfont, ttk
from typing import List, Optional, Tuple
try:
    import winreg
except ImportError:  # pragma: no cover
    winreg = None  # type: ignore[assignment]

try:
    from PIL import Image, ImageDraw, ImageTk

    HAS_PILLOW: bool = True
except ImportError:
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageTk = None  # type: ignore[assignment]
    HAS_PILLOW = False


THEME_MODE_SYSTEM = "system"
THEME_MODE_LIGHT = "light"
THEME_MODE_DARK = "dark"


@dataclass
class ThemePalette:
    """Anthropic / Claude 官方设计令牌配色板（可变 dataclass，支持深浅色原地热更新）。"""

    is_dark: bool = False

    # 层级背景色（[data-theme=color-light] / [data-theme=ivory] vs [data-theme=dark] / [data-theme=slate]）
    bg_root: str = "#F0EEE6"         # 外层工作区底色 (--color-ivory-medium / --color-slate-950)
    bg_header: str = "#FAF9F5"       # 顶部应用栏与底部状态栏 (--color-ivory-light / --color-slate-900)
    bg_card: str = "#FAF9F5"         # 卡片主体底色 (--color-ivory-light / --color-slate-850)
    bg_soft: str = "#F5F4ED"         # 轻柔工具条带 (--color-slate-100 / --color-slate-900)
    bg_elevated: str = "#E8E6DC"     # 凹陷工具条 / 悬浮底色 (--color-ivory-dark / --color-slate-800)
    bg_input: str = "#FFFFFF"        # 输入框 / 终端 / 卡片内嵌数据格纸面 (--color-slate-000 / --color-slate-950)
    bg_plot: str = "#FFFFFF"         # 示波器画布纸面 (--color-slate-000 / 暖黑曜石 #161615)

    # 边框与网格线（严禁使用纯黑 #000000）
    border: str = "#D1CFC5"          # 发丝级标准边框 (--color-cloud-light / --color-slate-700)
    border_faint: str = "#E8E6DC"    # 卡片内部分隔浅线 (--color-ivory-dark / #2A2927)
    border_subtle: str = "#E8E6DC"   # 卡片内部细分隔线别名 (--color-ivory-dark / #2A2927)
    border_strong: str = "#B0AEA5"   # 悬浮 / 交互态边框 (--color-cloud-medium / --color-slate-600)
    border_hover: str = "#87867F"    # 按压 / 强聚焦次边框 (--color-cloud-dark / --color-slate-550)
    grid_major: str = "#E8E6DC"      # 示波器主网格线
    grid_minor: str = "#F0EEE6"      # 示波器次网格线

    # 文本色阶（严禁使用低对比色作为可读文案）
    text_primary: str = "#141413"    # 主文字 (--color-slate-dark / --color-ivory-light)
    text_secondary: str = "#3D3D3A"  # 次级文字 (--color-slate-medium / --color-cloud-light)
    text_muted: str = "#5E5D59"      # 辅助说明 / 单位 / 时间戳 (--color-slate-light / --color-slate-450)
    text_disabled: str = "#87867F"   # 禁用态文字 (--color-cloud-dark / --color-slate-600)

    # 陶土主强调色 Clay (--color-clay)
    accent: str = "#D97757"          # 主 CTA / 焦点指示
    accent_hover: str = "#C66546"    # 悬浮态
    accent_pressed: str = "#B25638"  # 按下态
    accent_fg: str = "#FAF9F5"       # 陶土按钮浅象牙字色
    accent_soft: str = "#F8EBE6"     # 柔和陶土浅底（预设按钮 / 悬浮洗色）
    selection_bg: str = "#F2D5CB"    # 文本选中柔陶土底色（近似 #d9775780）

    # 橄榄成功色 Olive (--color-olive) + Cactus 柔面
    success: str = "#788C5D"         # 已连接 / LED 亮 / 校验通过
    success_text: str = "#586B41"    # 高对比度橄榄文字
    success_hover: str = "#66794D"
    success_pressed: str = "#556640"
    success_bg: str = "#BCD1CA"      # --color-cactus 柔面
    success_surface: str = "#EEF3E8" # 连接状态栏轻橄榄纸面
    success_fg: str = "#FAF9F5"

    # 晴空 / 焦点辅色 Sky & Focus
    sky: str = "#6A9BCC"             # --color-sky
    sky_text: str = "#3A6B9C"        # 高对比度晴空文字
    sky_bg: str = "#E8F0F8"          # 晴空柔底
    focus: str = "#2C84DB"           # --color-focus
    heather: str = "#CBCADB"         # --color-heather 柔面

    # 燕麦 + 陶土告警色 Oat & Clay
    warning: str = "#B85D3B"         # 高对比暖陶土告警文字
    warning_accent: str = "#D97757"  # 告警横幅左侧陶土色条
    warning_hover: str = "#D6CAB8"   # 燕麦按钮悬浮色
    warning_bg: str = "#E3DACC"      # --color-oat 告警横幅底色
    warning_border: str = "#C9BEB0"  # 燕麦边框
    warning_fg: str = "#141413"

    # 错误红 Error & Coral 柔面
    danger: str = "#BF4D43"          # --color-error（断开 / CRC 错帧 / 非法 HEX）
    danger_hover: str = "#A83E35"
    danger_pressed: str = "#91332B"
    danger_bg: str = "#EBCECE"       # --color-coral 故障注入按钮柔面
    danger_hover_bg: str = "#E5BEBE" # 故障注入按钮悬浮底色
    danger_surface: str = "#F7E9E8"  # 轻珊瑚错误条底色
    danger_border: str = "#DDAFAF"
    danger_fg: str = "#FAF9F5"

    # 无花果色 Fig（CH4 与虚拟 MCU 仿真标识）
    purple: str = "#C46686"          # --color-fig
    purple_text: str = "#9C4664"     # 高对比度无花果文字
    purple_bg: str = "#F5E8ED"

    # 终端与示波器辅助色
    tx_body_text: str = "#3B4D2B"    # 终端发送正文色
    dot_outline: str = "#FFFFFF"     # 示波器曲线末端圆点描边色

    # LED 指示灯中性色
    led_off: str = "#C2C0B6"         # --color-slate-350 / --color-slate-650
    led_ring: str = "#D1CFC5"        # --color-cloud-light / --color-slate-600
    led_well: str = "#F0EEE6"        # --color-ivory-medium / --color-slate-800

    # 4 通道示波器官方循环配色：Clay → Sky → Olive → Fig
    channel_colors: Tuple[str, str, str, str] = (
        "#D97757",  # CH1: Clay  温度(℃)
        "#6A9BCC",  # CH2: Sky   电压(V)
        "#788C5D",  # CH3: Olive 转速(RPM)
        "#C46686",  # CH4: Fig   自定义CH4
    )
    # 用于小号数值/徽章的高对比度通道色
    channel_text_colors: Tuple[str, str, str, str] = (
        "#B85637",  # CH1 Deep Clay
        "#3A6E9F",  # CH2 Deep Sky
        "#556B3D",  # CH3 Deep Olive
        "#9C4664",  # CH4 Deep Fig
    )


# 官方浅色模式配色板（Warm Ivory Light）
PALETTE_LIGHT = ThemePalette(is_dark=False)

# 官方深色模式配色板（Warm Slate Dark，严格构建自 anthropic-brand-style 21 级暖石板色阶，零纯黑/零冷蓝灰）
PALETTE_DARK = ThemePalette(
    is_dark=True,
    bg_root="#141413",         # --color-slate-950 暖炭黑底色
    bg_header="#1A1918",       # --color-slate-900 顶栏与底栏
    bg_card="#1F1E1D",         # --color-slate-850 暖暗卡片表面
    bg_soft="#1A1918",         # --color-slate-900 次级柔和工具条
    bg_elevated="#262624",     # --color-slate-800 悬浮与抬升层
    bg_input="#141413",        # --color-slate-950 终端、输入框与内嵌数据格背景
    bg_plot="#161615",         # 暖黑曜石示波器画布背景
    border="#3D3D3A",          # --color-slate-700 标准发丝边框
    border_faint="#2A2927",    # 卡片内部细分割线
    border_subtle="#2A2927",   # 卡片内部细分割线
    border_strong="#5E5D59",   # --color-slate-600 悬浮/交互强边框
    border_hover="#73726C",    # --color-slate-550 按压次边框
    grid_major="#2A2927",      # 示波器主网格线
    grid_minor="#201F1E",      # 示波器次网格线
    text_primary="#FAF9F5",    # --color-ivory-light 暖象牙主文字
    text_secondary="#D1CFC5",  # --color-cloud-light 次级文字
    text_muted="#9C9A92",      # --color-slate-450 高可读辅助说明文字
    text_disabled="#5E5D59",   # --color-slate-600 禁用文字
    accent="#D97757",          # Anthropic Clay
    accent_hover="#E28769",
    accent_pressed="#C66546",
    accent_fg="#FAF9F5",
    accent_soft="#36231C",
    selection_bg="#5C3528",
    success="#788C5D",         # Anthropic Olive
    success_text="#9BB07E",
    success_hover="#899E6B",
    success_pressed="#66794D",
    success_bg="#22291D",
    success_surface="#22291D",
    success_fg="#FAF9F5",
    sky="#6A9BCC",             # Anthropic Sky
    sky_text="#7BAAD9",
    sky_bg="#1D2630",
    focus="#7BAAD9",
    heather="#2D2C36",
    warning="#D97757",
    warning_accent="#D97757",
    warning_hover="#3A2E23",
    warning_bg="#2B231B",      # 暖暗燕麦告警横幅底色
    warning_border="#6E4736",
    warning_fg="#FAF9F5",
    danger="#CF5C52",
    danger_hover="#B8473D",
    danger_pressed="#A33B32",
    danger_bg="#331D1B",
    danger_hover_bg="#422421",
    danger_surface="#2E1A18",
    danger_border="#6E3530",
    danger_fg="#F9D7D4",
    purple="#D47496",          # Anthropic Fig (dark-tuned)
    purple_text="#DF8AA8",
    purple_bg="#2D1E24",
    tx_body_text="#A9BE8D",
    dot_outline="#FAF9F5",
    led_off="#4D4C48",         # --color-slate-650
    led_ring="#5E5D59",        # --color-slate-600
    led_well="#262624",        # --color-slate-800
    channel_colors=(
        "#E08060",  # CH1: Clay  温度(℃)
        "#78A9D9",  # CH2: Sky   电压(V)
        "#8FA670",  # CH3: Olive 转速(RPM)
        "#D47496",  # CH4: Fig   自定义CH4
    ),
    channel_text_colors=(
        "#E89276",  # CH1 Bright Clay
        "#8BB8E8",  # CH2 Bright Sky
        "#A3BA85",  # CH3 Bright Olive
        "#E08AA8",  # CH4 Bright Fig
    ),
)

# 全局共享可变配色实例，供所有 UI 子模块直接访问并在运行时原地热更新
THEME = ThemePalette()


def set_theme_palette(is_dark: bool) -> ThemePalette:
    """原地更新全局 `THEME` 配色实例（所有已导入 `THEME` 的子模块立即生效，零引用断裂）。"""
    src = PALETTE_DARK if is_dark else PALETTE_LIGHT
    THEME.__dict__.update(src.__dict__)
    return THEME


def detect_windows_dark_mode() -> bool:
    """探测 Windows 系统当前是否处于深色应用模式（AppsUseLightTheme == 0）。

    在非 Windows 平台或注册表不可读时安全回退为 `False`（浅色模式）。
    """
    if sys.platform != "win32" or winreg is None:
        return False
    key_path = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_READ) as key:
            for val_name in ("AppsUseLightTheme", "SystemUsesLightTheme"):
                try:
                    val, _ = winreg.QueryValueEx(key, val_name)
                    return int(val) == 0
                except FileNotFoundError:
                    continue
                except OSError:
                    continue
    except Exception:
        pass
    return False


def apply_window_titlebar_theme(root: tk.Misc, is_dark: bool) -> None:
    """同步 Windows 10/11 原生 DWM 标题栏深色/浅色沉浸式外观。"""
    if sys.platform != "win32":
        return
    try:
        toplevel = root.winfo_toplevel()
        raw_hwnd = int(toplevel.winfo_id())
        if not raw_hwnd:
            return
        user32 = ctypes.windll.user32
        parent_hwnd = int(user32.GetParent(wintypes.HWND(raw_hwnd)) or 0)
        hwnd = parent_hwnd if parent_hwnd else raw_hwnd
        val = ctypes.c_int(1 if is_dark else 0)
        dwmapi = ctypes.windll.dwmapi
        # DWMWA_USE_IMMERSIVE_DARK_MODE: Windows 11 / Win10 2004+ 为 20，旧版 Win10 为 19
        for attr in (20, 19):
            hr = dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(hwnd),
                ctypes.c_int(attr),
                ctypes.byref(val),
                ctypes.sizeof(val),
            )
            if hr == 0:
                break
    except Exception:
        pass


DESIGN_LOGICAL_W: float = 1400.0
DESIGN_LOGICAL_H: float = 860.0
MIN_DENSITY_FACTOR: float = 0.68


@dataclass
class UiMetrics:
    """运行时高 DPI、视口密度自适应与屏幕工作区度量对象。"""

    raw_dpi: float = 96.0
    raw_scale: float = 1.0
    density_factor: float = 1.0
    dpi: float = 96.0
    scale: float = 1.0
    tk_scaling: float = 96.0 / 72.0
    work_x: int = 0
    work_y: int = 0
    work_w: int = 1920
    work_h: int = 1040
    dpi_percent: int = 100
    effective_percent: int = 100
    root_id: int = 0


METRICS = UiMetrics()


@dataclass
class ThemeFonts:
    """运行时探测的纯无衬线字体表（100% Anthropic 无衬线体系，零衬线/零等宽）。"""

    sans_regular: str = "Noto Sans SC"
    sans_medium: str = "Noto Sans SC Medium"
    latin_regular: str = "Poppins"
    latin_medium: str = "Poppins Medium"
    medium_needs_bold_fallback: bool = False

    ui: Tuple = field(default_factory=lambda: ("Noto Sans SC", 9))
    ui_medium: Tuple = field(default_factory=lambda: ("Noto Sans SC Medium", 9))
    title: Tuple = field(default_factory=lambda: ("Noto Sans SC Medium", 10))
    header: Tuple = field(default_factory=lambda: ("Noto Sans SC Medium", 12))
    small: Tuple = field(default_factory=lambda: ("Noto Sans SC", 8))
    eyebrow: Tuple = field(default_factory=lambda: ("Poppins Medium", 8))
    latin: Tuple = field(default_factory=lambda: ("Poppins", 8))
    mono: Tuple = field(default_factory=lambda: ("Noto Sans SC", 9))
    mono_bold: Tuple = field(default_factory=lambda: ("Noto Sans SC Medium", 9))
    mono_sm: Tuple = field(default_factory=lambda: ("Noto Sans SC", 8))
    kpi: Tuple = field(default_factory=lambda: ("Noto Sans SC Medium", 12))
    kpi_sm: Tuple = field(default_factory=lambda: ("Noto Sans SC Medium", 10))


FONTS = ThemeFonts()

# 向后兼容的模块级字体导出常量（全部严格使用 Anthropic 无衬线体，在 init_fonts 后同步更新）
FONT_UI: Tuple = FONTS.ui
FONT_UI_BOLD: Tuple = FONTS.ui_medium
FONT_TITLE: Tuple = FONTS.title
FONT_HEADER: Tuple = FONTS.header
FONT_SMALL: Tuple = FONTS.small
FONT_EYEBROW: Tuple = FONTS.eyebrow
FONT_MONO: Tuple = FONTS.mono
FONT_MONO_BOLD: Tuple = FONTS.mono_bold
FONT_MONO_SM: Tuple = FONTS.mono_sm
FONT_KPI: Tuple = FONTS.kpi
FONT_KPI_SM: Tuple = FONTS.kpi_sm


def dp(px: float) -> int:
    """将 96 DPI 逻辑像素按当前显示器缩放倍率换算为整数物理像素。"""
    if px == 0:
        return 0
    scaled = px * METRICS.scale
    if px > 0:
        return max(1, int(round(scaled)))
    return -max(1, int(round(-scaled)))


def dp_f(px: float) -> float:
    """将 96 DPI 逻辑像素换算为浮点物理像素（适用于 Canvas 几何坐标/半径）。"""
    return float(px) * METRICS.scale


def get_dpi_scale() -> float:
    """返回当前窗口生效的视口自适应缩放倍率（0.68 ~ 3.0）。"""
    return METRICS.scale


def enable_high_dpi() -> None:
    """开启 Windows 高分屏 Per-Monitor V2 DPI 感知，彻底解决高分辨率与 125%~250% 缩放模糊。

    注意：必须在创建 `tk.Tk()` 之前调用；在非 Windows 平台或受限环境下静默跳过。
    """
    if sys.platform != "win32":
        return

    # 1. 首选 Windows 10 1703+ Per-Monitor V2 (-4)
    try:
        user32 = ctypes.windll.user32
        fn = user32.SetProcessDpiAwarenessContext
        fn.argtypes = [ctypes.c_void_p]
        fn.restype = wintypes.BOOL
        if fn(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass

    # 2. 次选 Per-Monitor V1 (2) -> System DPI Aware (1)
    for awareness in (2, 1):
        try:
            hr = ctypes.windll.shcore.SetProcessDpiAwareness(awareness)
            # S_OK (0) 或 E_ACCESSDENIED (已提前设置) 均可视为就绪
            if hr == 0 or hr == -2147024891:
                return
        except Exception:
            pass

    # 3. 兜底旧版 SetProcessDPIAware
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", _RECT),
        ("rcWork", _RECT),
        ("dwFlags", wintypes.DWORD),
    ]


def get_work_area(root: tk.Misc) -> Tuple[int, int, int, int]:
    """查询当前显示器扣除任务栏后的可用工作区 `(x, y, width, height)`（物理像素）。"""
    if sys.platform == "win32":
        user32 = ctypes.windll.user32
        try:
            hwnd = root.winfo_id()
            if hwnd:
                monitor = user32.MonitorFromWindow(wintypes.HWND(hwnd), 2)  # MONITOR_DEFAULTTONEAREST
                if monitor:
                    info = _MONITORINFO()
                    info.cbSize = ctypes.sizeof(_MONITORINFO)
                    if user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
                        r = info.rcWork
                        w = int(r.right - r.left)
                        h = int(r.bottom - r.top)
                        if w > 320 and h > 240:
                            return int(r.left), int(r.top), w, h
        except Exception:
            pass

        try:
            rect = _RECT()
            if user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):
                w = int(rect.right - rect.left)
                h = int(rect.bottom - rect.top)
                if w > 320 and h > 240:
                    return int(rect.left), int(rect.top), w, h
        except Exception:
            pass

    return 0, 0, max(800, int(root.winfo_screenwidth())), max(600, int(root.winfo_screenheight()))


def _query_window_dpi(root: tk.Misc) -> float:
    """按优先级精确探测窗口所在显示器的真实物理 DPI。"""
    if sys.platform == "win32":
        user32 = ctypes.windll.user32
        try:
            hwnd = root.winfo_id()
            if hwnd:
                dpi_val = int(user32.GetDpiForWindow(wintypes.HWND(hwnd)))
                if 72 <= dpi_val <= 480:
                    return float(dpi_val)
        except Exception:
            pass

        try:
            dpi_val = int(user32.GetDpiForSystem())
            if 72 <= dpi_val <= 480:
                return float(dpi_val)
        except Exception:
            pass

        try:
            hdc = user32.GetDC(0)
            if hdc:
                try:
                    dpi_val = int(ctypes.windll.gdi32.GetDeviceCaps(hdc, 88))  # LOGPIXELSX
                    if 72 <= dpi_val <= 480:
                        return float(dpi_val)
                finally:
                    user32.ReleaseDC(0, hdc)
        except Exception:
            pass

    try:
        dpi_tk = float(root.winfo_fpixels("1i"))
        if 72.0 <= dpi_tk <= 480.0:
            return dpi_tk
    except Exception:
        pass
    return 96.0


def init_fonts(root: tk.Misc) -> ThemeFonts:
    """在运行时探测已安装的 Anthropic 无衬线字体家族并刷新全局字体表。

    强制 100% 无衬线策略：
    - 中文/混排常规：`Noto Sans SC` → 回退 `Microsoft YaHei UI`
    - 中文/混排中等强调（字重 500）：`Noto Sans SC Medium`（绝不叠加 bold）→ 若未安装回退 `Microsoft YaHei UI` bold
    - 纯英文眉标/徽标：`Poppins Medium` / `Poppins` → 回退中文无衬线体 / `Arial`
    - 严禁使用任何衬线体或等宽体。
    """
    try:
        installed = set(tkfont.families(root))
    except Exception:
        installed = set()

    if "Noto Sans SC" in installed:
        sans_reg = "Noto Sans SC"
    elif "Microsoft YaHei UI" in installed:
        sans_reg = "Microsoft YaHei UI"
    elif "Segoe UI" in installed:
        sans_reg = "Segoe UI"
    else:
        sans_reg = "Arial"

    if "Noto Sans SC Medium" in installed:
        sans_med = "Noto Sans SC Medium"
        needs_bold = False
    else:
        sans_med = sans_reg
        needs_bold = True

    if "Poppins Medium" in installed:
        latin_med = "Poppins Medium"
        latin_med_bold = False
    elif "Poppins" in installed:
        latin_med = "Poppins"
        latin_med_bold = True
    else:
        latin_med = sans_med
        latin_med_bold = needs_bold

    if "Poppins" in installed:
        latin_reg = "Poppins"
    else:
        latin_reg = sans_reg

    def _med(size: int) -> Tuple:
        return (sans_med, size, "bold") if needs_bold else (sans_med, size)

    def _lat_med(size: int) -> Tuple:
        return (latin_med, size, "bold") if latin_med_bold else (latin_med, size)

    FONTS.sans_regular = sans_reg
    FONTS.sans_medium = sans_med
    FONTS.latin_regular = latin_reg
    FONTS.latin_medium = latin_med
    FONTS.medium_needs_bold_fallback = needs_bold

    # 所有字号采用正磅值（pt），随 tk scaling 自动缩放，杜绝二次缩放
    FONTS.ui = (sans_reg, 9)
    FONTS.ui_medium = _med(9)
    FONTS.title = _med(10)
    FONTS.header = _med(12)
    FONTS.small = (sans_reg, 8)
    FONTS.eyebrow = _lat_med(8)
    FONTS.latin = (latin_reg, 8)
    # 为保持接口向后兼容，原 MONO 槽位全部映射为纯 Anthropic 无衬线体
    FONTS.mono = (sans_reg, 9)
    FONTS.mono_bold = _med(9)
    FONTS.mono_sm = (sans_reg, 8)
    FONTS.kpi = _med(12)
    FONTS.kpi_sm = _med(10)

    # 同步刷新模块级常量，兼容旧式导入
    global FONT_UI, FONT_UI_BOLD, FONT_TITLE, FONT_HEADER, FONT_SMALL, FONT_EYEBROW
    global FONT_MONO, FONT_MONO_BOLD, FONT_MONO_SM, FONT_KPI, FONT_KPI_SM
    FONT_UI = FONTS.ui
    FONT_UI_BOLD = FONTS.ui_medium
    FONT_TITLE = FONTS.title
    FONT_HEADER = FONTS.header
    FONT_SMALL = FONTS.small
    FONT_EYEBROW = FONTS.eyebrow
    FONT_MONO = FONTS.mono
    FONT_MONO_BOLD = FONTS.mono_bold
    FONT_MONO_SM = FONTS.mono_sm
    FONT_KPI = FONTS.kpi
    FONT_KPI_SM = FONTS.kpi_sm

    return FONTS


def init_dpi_scaling(
    root: tk.Misc,
    *,
    override_scale: Optional[float] = None,
) -> UiMetrics:
    """初始化并同步当前 Tk 根窗口的视口自适应缩放倍率、tk scaling 与无衬线字体表。

    核心机制（Viewport-Aware Adaptive Scaling）：
    1. 读取显示器物理 DPI (`raw_dpi`) 与系统缩放 (`raw_scale = clamp(raw_dpi/96, 1.0, 3.0)`)；
    2. 查询 Windows 去除任务栏后的真实工作区 `(work_w, work_h)`，换算可用逻辑视口
       `(logical_w, logical_h) = (work_w / raw_scale, work_h / raw_scale)`；
    3. 相对舒适设计基准 `1400×860` 计算视口密度适配因子
       `density_factor = clamp(min(1.0, logical_w/1400, logical_h/860), 0.68, 1.0)`；
    4. `effective_scale = raw_scale * density_factor`（若显式传入 `override_scale` 则直接限幅至 `[0.75, 3.0]`），
       并同步 `tk scaling = (effective_scale * 96.0) / 72.0`，使 `dp()` 像素尺寸与正磅值字体 100% 同步缩放。
    """
    toplevel = root.winfo_toplevel()
    try:
        toplevel.update_idletasks()
    except Exception:
        pass

    raw_dpi = _query_window_dpi(toplevel)
    raw_scale = max(1.0, min(3.0, raw_dpi / 96.0))
    wx, wy, ww, wh = get_work_area(toplevel)

    logical_w = ww / raw_scale
    logical_h = wh / raw_scale
    fit_w = logical_w / DESIGN_LOGICAL_W
    fit_h = logical_h / DESIGN_LOGICAL_H
    auto_density = max(MIN_DENSITY_FACTOR, min(1.0, fit_w, fit_h))

    if override_scale is not None:
        effective_scale = max(0.75, min(3.0, float(override_scale)))
        density_factor = effective_scale / raw_scale
    else:
        density_factor = auto_density
        effective_scale = raw_scale * density_factor

    effective_dpi = effective_scale * 96.0
    tk_scaling = effective_dpi / 72.0

    try:
        toplevel.tk.call("tk", "scaling", tk_scaling)
    except Exception:
        pass

    METRICS.raw_dpi = raw_dpi
    METRICS.raw_scale = raw_scale
    METRICS.density_factor = density_factor
    METRICS.dpi = effective_dpi
    METRICS.scale = effective_scale
    METRICS.tk_scaling = tk_scaling
    METRICS.work_x = wx
    METRICS.work_y = wy
    METRICS.work_w = ww
    METRICS.work_h = wh
    METRICS.dpi_percent = int(round(raw_scale * 100.0))
    METRICS.effective_percent = int(round(effective_scale * 100.0))
    METRICS.root_id = id(toplevel)

    init_fonts(toplevel)
    return METRICS


def ensure_dpi_scaling(widget: tk.Misc) -> UiMetrics:
    """幂等保护：若组件被独立实例化（如单元测试直接创建 WaveformCanvas），自动完成 DPI 与字体初始化。"""
    toplevel = widget.winfo_toplevel()
    if METRICS.root_id != id(toplevel):
        return init_dpi_scaling(toplevel)
    return METRICS


def _user_fonts_dir() -> Optional[Path]:
    local_app = os.environ.get("LOCALAPPDATA", "")
    if not local_app:
        return None
    p = Path(local_app) / "Microsoft" / "Windows" / "Fonts"
    return p if p.is_dir() else None


def find_medium_font_path() -> Optional[Path]:
    """查找 Anthropic 无衬线 Medium 字体文件（Noto Sans SC Medium），供 Pillow 导出 PNG 标题与强调文本使用。"""
    candidates = [
        Path(r"C:\Windows\Fonts\Noto Sans SC Medium (TrueType).otf"),
    ]
    user_dir = _user_fonts_dir()
    if user_dir is not None:
        candidates.extend(
            [
                user_dir / "NotoSansSC-Medium.ttf",
                user_dir / "NotoSansSC-Medium.otf",
                user_dir / "NotoSansSC-Regular.ttf",
            ]
        )
    candidates.extend(
        [
            Path(r"C:\Windows\Fonts\Noto Sans SC (TrueType).otf"),
            Path(r"C:\Windows\Fonts\msyh.ttc"),
            Path(r"C:\Windows\Fonts\segoeui.ttf"),
            Path(r"C:\Windows\Fonts\arial.ttf"),
        ]
    )
    for path in candidates:
        if path.is_file():
            return path
    return None


def find_chinese_font_path() -> Optional[Path]:
    """查找 Anthropic 无衬线 Regular 字体文件（Noto Sans SC），供 Pillow 导出 PNG 标签与刻度使用。"""
    candidates = []
    user_dir = _user_fonts_dir()
    if user_dir is not None:
        candidates.extend(
            [
                user_dir / "NotoSansSC-Regular.ttf",
                user_dir / "NotoSansSC-Regular.otf",
            ]
        )
    candidates.extend(
        [
            Path(r"C:\Windows\Fonts\Noto Sans SC (TrueType).otf"),
            Path(r"C:\Windows\Fonts\Noto Sans SC Medium (TrueType).otf"),
            Path(r"C:\Windows\Fonts\msyh.ttc"),
            Path(r"C:\Windows\Fonts\segoeui.ttf"),
            Path(r"C:\Windows\Fonts\arial.ttf"),
        ]
    )
    for path in candidates:
        if path.is_file():
            return path
    return None


def find_latin_medium_font_path() -> Optional[Path]:
    """查找纯英文眉标/徽标字体（Poppins Medium），用于 Pillow PNG 顶部产品编号徽章。"""
    user_dir = _user_fonts_dir()
    candidates = []
    if user_dir is not None:
        candidates.extend(
            [
                user_dir / "Poppins-Medium.ttf",
                user_dir / "Poppins-Regular.ttf",
            ]
        )
    candidates.extend(
        [
            Path(r"C:\Windows\Fonts\Poppins-Medium.ttf"),
            Path(r"C:\Windows\Fonts\arial.ttf"),
        ]
    )
    for path in candidates:
        if path.is_file():
            return path
    return find_medium_font_path()


def find_mono_font_path() -> Optional[Path]:
    """保持旧签名兼容：按用户无衬线字体指令，统一返回 Anthropic 无衬线字体（不使用等宽/衬线体）。"""
    return find_chinese_font_path()


def _make_check_icon(
    root: tk.Misc,
    size: int,
    *,
    fill: str,
    border: str,
    check_color: Optional[str] = None,
    right_pad: int = 0,
) -> ImageTk.PhotoImage:
    """用 Pillow 4× 超采样生成抗锯齿圆角复选框图标（现代对勾 ✓，取代 clam 老式叉号 ×）。"""
    ss = 4
    s = max(10, int(size))
    pad_r = max(0, int(right_pad))
    W = (s + pad_r) * ss
    H = s * ss
    S = s * ss

    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    radius = max(2 * ss, int(round(S * 0.24)))
    bw = max(ss, int(round(S * 0.085)))
    inset = bw // 2
    draw.rounded_rectangle(
        [inset, inset, S - 1 - inset, S - 1 - inset],
        radius=radius,
        fill=fill,
        outline=border,
        width=bw,
    )
    if check_color:
        pts = [
            (S * 0.23, S * 0.52),
            (S * 0.42, S * 0.71),
            (S * 0.77, S * 0.30),
        ]
        stroke = max(ss, int(round(S * 0.125)))
        draw.line(pts, fill=check_color, width=stroke, joint="curve")
        # 在折线端点补微小圆帽使对勾端头更柔滑
        cap_r = stroke * 0.44
        for px, py in pts:
            draw.ellipse([px - cap_r, py - cap_r, px + cap_r, py + cap_r], fill=check_color)

    out = img.resize((s + pad_r, s), Image.Resampling.LANCZOS)
    return ImageTk.PhotoImage(out, master=root)


def _make_radio_icon(
    root: tk.Misc,
    size: int,
    *,
    fill: str,
    border: str,
    dot_color: Optional[str] = None,
    right_pad: int = 0,
) -> ImageTk.PhotoImage:
    """用 Pillow 4× 超采样生成抗锯齿单选框圆形图标。"""
    ss = 4
    s = max(10, int(size))
    pad_r = max(0, int(right_pad))
    W = (s + pad_r) * ss
    H = s * ss
    S = s * ss

    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    bw = max(ss, int(round(S * 0.09)))
    inset = bw // 2
    draw.ellipse(
        [inset, inset, S - 1 - inset, S - 1 - inset],
        fill=fill,
        outline=border,
        width=bw,
    )
    if dot_color:
        m = int(round(S * 0.27))
        draw.ellipse([m, m, S - 1 - m, S - 1 - m], fill=dot_color)

    out = img.resize((s + pad_r, s), Image.Resampling.LANCZOS)
    return ImageTk.PhotoImage(out, master=root)


def _store_theme_image(root: tk.Misc, img: ImageTk.PhotoImage) -> ImageTk.PhotoImage:
    """将 PhotoImage 绑定到对应 Tk 根窗口生命周期，杜绝 GC 提前回收或跨根冲突。"""
    toplevel = root.winfo_toplevel()
    bag: List[ImageTk.PhotoImage] = getattr(toplevel, "_anthropic_theme_images", None)  # type: ignore[assignment]
    if bag is None:
        bag = []
        setattr(toplevel, "_anthropic_theme_images", bag)
    bag.append(img)
    return img


def register_channel_check_style(
    widget: tk.Misc,
    ch_index: int,
    ch_color: str,
) -> str:
    """为示波器第 ch_index 通道注册带通道主题色的复选框样式（有 Pillow 时启用 4× 抗锯齿对勾，缺失时优雅退回原生指示器）。"""
    ensure_dpi_scaling(widget)
    toplevel = widget.winfo_toplevel()
    style = ttk.Style(toplevel)
    c = THEME
    mode_tag = "dark" if c.is_dark else "light"
    style_name = f"Ch{ch_index}.TCheckbutton"
    box_sz = dp(14)
    gap_r = dp(5)
    elem_name = f"Anthropic.Ch{ch_index}.check.{mode_tag}.{ch_color.lstrip('#')}.{box_sz}"
    try:
        if HAS_PILLOW:
            if elem_name not in style.element_names():
                img_off = _store_theme_image(
                    toplevel,
                    _make_check_icon(toplevel, box_sz, fill=c.bg_input, border=c.border_strong, right_pad=gap_r),
                )
                img_hover = _store_theme_image(
                    toplevel,
                    _make_check_icon(toplevel, box_sz, fill=c.bg_input, border=ch_color, right_pad=gap_r),
                )
                img_on = _store_theme_image(
                    toplevel,
                    _make_check_icon(toplevel, box_sz, fill=ch_color, border=ch_color, check_color=c.accent_fg, right_pad=gap_r),
                )
                img_dis = _store_theme_image(
                    toplevel,
                    _make_check_icon(toplevel, box_sz, fill=c.bg_elevated, border=c.border, right_pad=gap_r),
                )
                style.element_create(
                    elem_name,
                    "image",
                    img_off,
                    ("disabled", img_dis),
                    ("selected", img_on),
                    ("active", img_hover),
                    sticky="",
                )
            style.layout(
                style_name,
                [
                    (
                        "Checkbutton.padding",
                        {
                            "sticky": "nswe",
                            "children": [
                                (elem_name, {"side": "left", "sticky": ""}),
                                (
                                    "Checkbutton.focus",
                                    {
                                        "side": "left",
                                        "sticky": "w",
                                        "children": [("Checkbutton.label", {"sticky": "nswe"})],
                                    },
                                ),
                            ],
                        },
                    )
                ],
            )
            style.configure(
                style_name,
                background=c.bg_input,
                foreground=c.text_primary,
                font=FONTS.small,
                padding=(dp(1), dp(1)),
            )
            style.map(
                style_name,
                background=[("active", c.bg_input)],
                foreground=[("disabled", c.text_disabled)],
            )
        else:
            style.configure(
                style_name,
                background=c.bg_input,
                foreground=c.text_primary,
                font=FONTS.small,
                padding=(dp(1), dp(1)),
                indicatorsize=dp(14),
                indicatorbackground=c.bg_input,
                indicatorforeground=c.accent_fg,
            )
            style.map(
                style_name,
                background=[("active", c.bg_input)],
                foreground=[("disabled", c.text_disabled)],
                indicatorbackground=[("disabled", c.bg_elevated), ("selected", ch_color)],
            )
    except tk.TclError:
        pass
    return style_name


def _apply_indicator_elements(
    root: tk.Tk,
    style: ttk.Style,
    c: ThemePalette,
) -> Tuple[Optional[list], Optional[list]]:
    """注册 4× 超采样自定义复选/单选指示器元素；当 Pillow 不可用时安全返回 (None, None) 保留 clam 原生指示器。"""
    if not HAS_PILLOW:
        return None, None

    chk_sz = dp(15)
    chk_gap = dp(6)
    mode_tag = "dark" if c.is_dark else "light"
    chk_elem = f"Anthropic.Check.indicator.{mode_tag}.{chk_sz}"
    rad_elem = f"Anthropic.Radio.indicator.{mode_tag}.{chk_sz}"

    if chk_elem not in style.element_names():
        c_off = _store_theme_image(
            root,
            _make_check_icon(root, chk_sz, fill=c.bg_input, border=c.border_strong, right_pad=chk_gap),
        )
        c_hover = _store_theme_image(
            root,
            _make_check_icon(root, chk_sz, fill=c.bg_input, border=c.accent, right_pad=chk_gap),
        )
        c_on = _store_theme_image(
            root,
            _make_check_icon(root, chk_sz, fill=c.accent, border=c.accent, check_color=c.accent_fg, right_pad=chk_gap),
        )
        c_on_hover = _store_theme_image(
            root,
            _make_check_icon(root, chk_sz, fill=c.accent_hover, border=c.accent_hover, check_color=c.accent_fg, right_pad=chk_gap),
        )
        c_dis = _store_theme_image(
            root,
            _make_check_icon(root, chk_sz, fill=c.bg_elevated, border=c.border, right_pad=chk_gap),
        )
        c_dis_on = _store_theme_image(
            root,
            _make_check_icon(root, chk_sz, fill=c.border, border=c.border, check_color=c.bg_card, right_pad=chk_gap),
        )
        style.element_create(
            chk_elem,
            "image",
            c_off,
            ("disabled", "selected", c_dis_on),
            ("disabled", c_dis),
            ("selected", "active", c_on_hover),
            ("selected", c_on),
            ("active", c_hover),
            sticky="",
        )

    if rad_elem not in style.element_names():
        r_off = _store_theme_image(
            root,
            _make_radio_icon(root, chk_sz, fill=c.bg_input, border=c.border_strong, right_pad=chk_gap),
        )
        r_hover = _store_theme_image(
            root,
            _make_radio_icon(root, chk_sz, fill=c.bg_input, border=c.accent, right_pad=chk_gap),
        )
        r_on = _store_theme_image(
            root,
            _make_radio_icon(root, chk_sz, fill=c.bg_input, border=c.accent, dot_color=c.accent, right_pad=chk_gap),
        )
        r_dis = _store_theme_image(
            root,
            _make_radio_icon(root, chk_sz, fill=c.bg_elevated, border=c.border, right_pad=chk_gap),
        )
        r_dis_on = _store_theme_image(
            root,
            _make_radio_icon(root, chk_sz, fill=c.bg_elevated, border=c.border_strong, dot_color=c.border_strong, right_pad=chk_gap),
        )
        style.element_create(
            rad_elem,
            "image",
            r_off,
            ("disabled", "selected", r_dis_on),
            ("disabled", r_dis),
            ("selected", r_on),
            ("active", r_hover),
            sticky="",
        )

    chk_layout = [
        (
            "Checkbutton.padding",
            {
                "sticky": "nswe",
                "children": [
                    (chk_elem, {"side": "left", "sticky": ""}),
                    (
                        "Checkbutton.focus",
                        {
                            "side": "left",
                            "sticky": "w",
                            "children": [("Checkbutton.label", {"sticky": "nswe"})],
                        },
                    ),
                ],
            },
        )
    ]
    rad_layout = [
        (
            "Radiobutton.padding",
            {
                "sticky": "nswe",
                "children": [
                    (rad_elem, {"side": "left", "sticky": ""}),
                    (
                        "Radiobutton.focus",
                        {
                            "side": "left",
                            "sticky": "w",
                            "children": [("Radiobutton.label", {"sticky": "nswe"})],
                        },
                    ),
                ],
            },
        )
    ]
    return chk_layout, rad_layout


def apply_theme(root: tk.Tk, *, is_dark: Optional[bool] = None) -> ttk.Style:
    """将 Anthropic / Claude 视觉系统（暖象牙浅色或暖石板深色）应用到 Tk 根窗口与全部 ttk 控件。"""
    if is_dark is not None:
        set_theme_palette(bool(is_dark))
    ensure_dpi_scaling(root)
    c = THEME
    f = FONTS
    root.configure(bg=c.bg_root)
    apply_window_titlebar_theme(root, c.is_dark)

    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass

    # 设置原生 Combobox 下拉弹出列表配色
    root.option_add("*TCombobox*Listbox*Background", c.bg_input)
    root.option_add("*TCombobox*Listbox*Foreground", c.text_primary)
    root.option_add("*TCombobox*Listbox*selectBackground", c.selection_bg)
    root.option_add("*TCombobox*Listbox*selectForeground", c.text_primary)
    root.option_add("*TCombobox*Listbox*Font", f.ui)

    # ---- 基础通用样式 ----
    style.configure(
        ".",
        background=c.bg_root,
        foreground=c.text_primary,
        font=f.ui,
        bordercolor=c.border,
        darkcolor=c.border,
        lightcolor=c.bg_card,
        troughcolor=c.bg_elevated,
        focuscolor=c.focus,
        selectbackground=c.selection_bg,
        selectforeground=c.text_primary,
    )

    # ---- 容器 Frame ----
    style.configure("TFrame", background=c.bg_root)
    style.configure("Header.TFrame", background=c.bg_header)
    style.configure("Card.TFrame", background=c.bg_card)
    style.configure("Soft.TFrame", background=c.bg_soft)
    style.configure("Elevated.TFrame", background=c.bg_elevated)
    style.configure("Input.TFrame", background=c.bg_input)
    style.configure("Banner.TFrame", background=c.warning_bg)
    style.configure("StatusBar.TFrame", background=c.bg_header)

    # ---- 保留兼容的分组框样式（主界面改用 SectionCard，此处留作兜底） ----
    style.configure(
        "Card.TLabelframe",
        background=c.bg_card,
        bordercolor=c.border,
        lightcolor=c.border,
        darkcolor=c.border,
        borderwidth=1,
        relief="solid",
    )
    style.configure(
        "Card.TLabelframe.Label",
        background=c.bg_card,
        foreground=c.text_primary,
        font=f.title,
        padding=(dp(4), 0),
    )

    # ---- 标签 Label ----
    style.configure("TLabel", background=c.bg_root, foreground=c.text_primary, font=f.ui)
    style.configure("Header.TLabel", background=c.bg_header, foreground=c.text_primary, font=f.header)
    style.configure("HeaderMuted.TLabel", background=c.bg_header, foreground=c.text_muted, font=f.small)
    style.configure("Card.TLabel", background=c.bg_card, foreground=c.text_primary, font=f.ui)
    style.configure("CardBold.TLabel", background=c.bg_card, foreground=c.text_primary, font=f.ui_medium)
    style.configure("CardTitle.TLabel", background=c.bg_card, foreground=c.text_primary, font=f.title)
    style.configure("CardMuted.TLabel", background=c.bg_card, foreground=c.text_muted, font=f.small)
    style.configure("CardMono.TLabel", background=c.bg_card, foreground=c.text_primary, font=f.ui_medium)
    style.configure("Soft.TLabel", background=c.bg_soft, foreground=c.text_primary, font=f.ui)
    style.configure("SoftMuted.TLabel", background=c.bg_soft, foreground=c.text_muted, font=f.small)
    style.configure("Elevated.TLabel", background=c.bg_elevated, foreground=c.text_primary, font=f.ui)
    style.configure("ElevatedMuted.TLabel", background=c.bg_elevated, foreground=c.text_muted, font=f.small)
    style.configure("ElevatedMono.TLabel", background=c.bg_elevated, foreground=c.text_secondary, font=f.small)
    style.configure("StatusBar.TLabel", background=c.bg_header, foreground=c.text_secondary, font=f.small)
    style.configure("StatusBarMono.TLabel", background=c.bg_header, foreground=c.text_primary, font=f.ui_medium)

    # 语义文字标签
    style.configure("Success.TLabel", background=c.bg_card, foreground=c.success_text, font=f.ui_medium)
    style.configure("Warning.TLabel", background=c.bg_card, foreground=c.warning, font=f.ui_medium)
    style.configure("Danger.TLabel", background=c.bg_card, foreground=c.danger, font=f.ui_medium)
    style.configure("Purple.TLabel", background=c.bg_card, foreground=c.purple_text, font=f.ui_medium)
    style.configure("BannerTitle.TLabel", background=c.warning_bg, foreground=c.text_primary, font=f.ui_medium)
    style.configure("BannerText.TLabel", background=c.warning_bg, foreground=c.text_secondary, font=f.small)

    # ---- 按钮 Button 家族（克制扁平 + 1px 发丝边，全部 width=0 按内容+dp内边距自然舒展） ----
    style.configure(
        "TButton",
        background=c.bg_input,
        foreground=c.text_primary,
        bordercolor=c.border,
        lightcolor=c.bg_input,
        darkcolor=c.bg_input,
        font=f.ui,
        padding=(dp(12), dp(6)),
        relief="solid",
        borderwidth=1,
        width=0,
    )
    style.map(
        "TButton",
        background=[
            ("disabled", c.bg_soft),
            ("pressed", c.border_faint),
            ("active", c.bg_elevated),
        ],
        foreground=[("disabled", c.text_disabled)],
        bordercolor=[
            ("disabled", c.border_faint),
            ("pressed", c.border_hover),
            ("active", c.border_strong),
        ],
        lightcolor=[("active", c.bg_elevated), ("pressed", c.border_faint)],
        darkcolor=[("active", c.bg_elevated), ("pressed", c.border_faint)],
    )

    # 紧凑工具栏按钮
    style.configure(
        "Tool.TButton",
        background=c.bg_input,
        foreground=c.text_primary,
        bordercolor=c.border,
        lightcolor=c.bg_input,
        darkcolor=c.bg_input,
        font=f.small,
        padding=(dp(8), dp(3)),
        relief="solid",
        borderwidth=1,
        width=0,
    )
    style.map(
        "Tool.TButton",
        background=[
            ("disabled", c.bg_soft),
            ("pressed", c.border),
            ("active", c.bg_elevated),
        ],
        foreground=[("disabled", c.text_disabled)],
        bordercolor=[
            ("disabled", c.border_faint),
            ("active", c.border_strong),
        ],
        lightcolor=[("active", c.bg_elevated)],
        darkcolor=[("active", c.bg_elevated)],
    )

    # 紧凑工具栏下拉菜单按钮（保留 clam Menubutton.indicator 下拉三角指示器）
    style.configure(
        "Tool.TMenubutton",
        background=c.bg_input,
        foreground=c.text_primary,
        bordercolor=c.border,
        lightcolor=c.bg_input,
        darkcolor=c.bg_input,
        font=f.small,
        padding=(dp(8), dp(3)),
        relief="solid",
        borderwidth=1,
        width=0,
        arrowcolor=c.text_secondary,
        arrowsize=dp(4),
        arrowpadding=(dp(2), 0),
    )
    style.map(
        "Tool.TMenubutton",
        background=[
            ("disabled", c.bg_soft),
            ("pressed", c.border),
            ("active", c.bg_elevated),
        ],
        foreground=[("disabled", c.text_disabled)],
        bordercolor=[
            ("disabled", c.border_faint),
            ("active", c.border_strong),
        ],
        lightcolor=[("active", c.bg_elevated)],
        darkcolor=[("active", c.bg_elevated)],
        arrowcolor=[("disabled", c.text_disabled), ("active", c.accent)],
    )

    # 快捷预设指令按钮
    style.configure(
        "Preset.TButton",
        background=c.bg_input,
        foreground=c.text_secondary,
        bordercolor=c.border,
        lightcolor=c.bg_input,
        darkcolor=c.bg_input,
        font=f.small,
        padding=(dp(7), dp(2)),
        relief="solid",
        borderwidth=1,
        width=0,
    )
    style.map(
        "Preset.TButton",
        background=[
            ("disabled", c.bg_soft),
            ("pressed", c.selection_bg),
            ("active", c.accent_soft),
        ],
        foreground=[
            ("disabled", c.text_disabled),
            ("active", c.accent_hover if c.is_dark else c.accent_pressed),
            ("pressed", c.text_primary),
        ],
        bordercolor=[
            ("disabled", c.border_faint),
            ("active", c.accent),
        ],
        lightcolor=[("active", c.accent_soft)],
        darkcolor=[("active", c.accent_soft)],
    )

    # 主强调按钮（陶土 Clay #D97757）
    style.configure(
        "Primary.TButton",
        background=c.accent,
        foreground=c.accent_fg,
        bordercolor=c.accent,
        lightcolor=c.accent,
        darkcolor=c.accent,
        font=f.ui_medium,
        padding=(dp(11), dp(4)),
        relief="flat",
        borderwidth=1,
        width=0,
        justify="center",
    )
    style.map(
        "Primary.TButton",
        background=[
            ("disabled", c.bg_elevated),
            ("pressed", c.accent_pressed),
            ("active", c.accent_hover),
        ],
        foreground=[("disabled", c.text_disabled), ("active", c.accent_fg)],
        bordercolor=[
            ("disabled", c.border),
            ("pressed", c.accent_pressed),
            ("active", c.accent_hover),
        ],
    )

    # 成功按钮（橄榄 Olive #788C5D：打开串口 / 开灯 ON / 播放）
    style.configure(
        "Success.TButton",
        background=c.success,
        foreground=c.success_fg,
        bordercolor=c.success,
        lightcolor=c.success,
        darkcolor=c.success,
        font=f.ui_medium,
        padding=(dp(11), dp(4)),
        relief="flat",
        borderwidth=1,
        width=0,
    )
    style.map(
        "Success.TButton",
        background=[
            ("disabled", c.bg_elevated),
            ("pressed", c.success_pressed),
            ("active", c.success_hover),
        ],
        foreground=[("disabled", c.text_disabled), ("active", c.success_fg)],
        bordercolor=[
            ("disabled", c.border),
            ("pressed", c.success_pressed),
            ("active", c.success_hover),
        ],
    )

    # 危险按钮（错误红 Error：关闭串口）
    style.configure(
        "Danger.TButton",
        background=c.danger,
        foreground=c.danger_fg,
        bordercolor=c.danger,
        lightcolor=c.danger,
        darkcolor=c.danger,
        font=f.ui_medium,
        padding=(dp(11), dp(4)),
        relief="flat",
        borderwidth=1,
        width=0,
    )
    style.map(
        "Danger.TButton",
        background=[
            ("disabled", c.bg_elevated),
            ("pressed", c.danger_pressed),
            ("active", c.danger_hover),
        ],
        foreground=[("disabled", c.text_disabled), ("active", c.danger_fg)],
        bordercolor=[
            ("disabled", c.border),
            ("pressed", c.danger_pressed),
            ("active", c.danger_hover),
        ],
    )

    # 暖燕麦按钮（LED 闪烁 / 告警条关闭）
    style.configure(
        "Warning.TButton",
        background=c.warning_bg,
        foreground=c.warning_fg,
        bordercolor=c.warning_border,
        lightcolor=c.warning_bg,
        darkcolor=c.warning_bg,
        font=f.ui_medium,
        padding=(dp(10), dp(5)),
        relief="solid",
        borderwidth=1,
        width=0,
    )
    style.map(
        "Warning.TButton",
        background=[
            ("disabled", c.bg_soft),
            ("pressed", c.warning_border),
            ("active", c.warning_hover),
        ],
        foreground=[("disabled", c.text_disabled)],
        bordercolor=[("disabled", c.border_faint), ("active", c.accent)],
        lightcolor=[("active", c.warning_hover)],
        darkcolor=[("active", c.warning_hover)],
    )

    # 故障注入次级按钮（柔和珊瑚底 Coral + Error 红字）
    style.configure(
        "Fault.TButton",
        background=c.danger_bg,
        foreground=c.danger_fg if c.is_dark else c.danger,
        bordercolor=c.danger_border,
        lightcolor=c.danger_bg,
        darkcolor=c.danger_bg,
        font=f.small,
        padding=(dp(8), dp(5)),
        relief="solid",
        borderwidth=1,
        width=0,
    )
    style.map(
        "Fault.TButton",
        background=[
            ("disabled", c.bg_soft),
            ("pressed", c.danger),
            ("active", c.danger_hover_bg),
        ],
        foreground=[
            ("disabled", c.text_disabled),
            ("pressed", c.danger_fg),
            ("active", c.danger_fg if c.is_dark else c.danger_pressed),
        ],
        bordercolor=[
            ("disabled", c.border_faint),
            ("active", c.danger),
        ],
        lightcolor=[("active", c.danger_hover_bg)],
        darkcolor=[("active", c.danger_hover_bg)],
    )

    # ---- 输入类控件 Entry / Combobox / Spinbox ----
    style.configure(
        "TEntry",
        fieldbackground=c.bg_input,
        foreground=c.text_primary,
        insertcolor=c.accent,
        bordercolor=c.border,
        lightcolor=c.bg_input,
        darkcolor=c.bg_input,
        padding=(dp(6), dp(3)),
        insertwidth=max(1, dp(1.5)),
    )
    style.map(
        "TEntry",
        bordercolor=[("focus", c.accent), ("disabled", c.border_faint)],
        lightcolor=[("focus", c.accent)],
        fieldbackground=[("disabled", c.bg_soft), ("readonly", c.bg_soft)],
        foreground=[("disabled", c.text_disabled)],
    )

    style.configure(
        "TCombobox",
        fieldbackground=c.bg_input,
        background=c.bg_soft,
        foreground=c.text_primary,
        arrowcolor=c.text_secondary,
        arrowsize=dp(13),
        bordercolor=c.border,
        lightcolor=c.bg_input,
        darkcolor=c.bg_input,
        padding=(dp(6), dp(3)),
    )
    style.map(
        "TCombobox",
        fieldbackground=[
            ("disabled", c.bg_soft),
            ("readonly", "focus", c.bg_input),
            ("readonly", c.bg_input),
        ],
        foreground=[
            ("disabled", c.text_disabled),
            ("readonly", "focus", c.text_primary),
            ("readonly", c.text_primary),
        ],
        background=[
            ("disabled", c.bg_soft),
            ("pressed", c.bg_elevated),
            ("active", c.bg_elevated),
        ],
        bordercolor=[
            ("disabled", c.border_faint),
            ("focus", c.accent),
            ("active", c.border_strong),
        ],
        lightcolor=[("focus", c.accent)],
        arrowcolor=[("disabled", c.text_disabled), ("active", c.accent)],
    )

    style.configure(
        "TSpinbox",
        fieldbackground=c.bg_input,
        background=c.bg_soft,
        foreground=c.text_primary,
        arrowcolor=c.text_secondary,
        arrowsize=dp(11),
        bordercolor=c.border,
        lightcolor=c.bg_input,
        darkcolor=c.bg_input,
        padding=(dp(5), dp(3)),
    )
    style.map(
        "TSpinbox",
        fieldbackground=[("disabled", c.bg_soft)],
        foreground=[("disabled", c.text_disabled)],
        background=[("active", c.bg_elevated), ("disabled", c.bg_soft)],
        bordercolor=[("disabled", c.border_faint), ("focus", c.accent)],
        arrowcolor=[("disabled", c.text_disabled), ("active", c.accent)],
    )

    # ---- 复选框 Checkbutton / 单选框 Radiobutton（有 Pillow 时启用 4× 抗锯齿图标，缺失时保留 clam 原生指示器） ----
    chk_layout, rad_layout = _apply_indicator_elements(root, style, c)

    for prefix, bg_col in [
        ("", c.bg_root),
        ("Card.", c.bg_card),
        ("Soft.", c.bg_soft),
        ("Elevated.", c.bg_elevated),
        ("Paper.", c.bg_input),
    ]:
        if chk_layout is not None:
            style.layout(f"{prefix}TCheckbutton", chk_layout)
            style.configure(
                f"{prefix}TCheckbutton",
                background=bg_col,
                foreground=c.text_primary,
                font=f.ui,
                padding=(dp(2), dp(2)),
            )
            style.map(
                f"{prefix}TCheckbutton",
                background=[("active", bg_col)],
                foreground=[("disabled", c.text_disabled)],
            )
        else:
            style.configure(
                f"{prefix}TCheckbutton",
                background=bg_col,
                foreground=c.text_primary,
                font=f.ui,
                padding=(dp(2), dp(2)),
                indicatorsize=dp(14),
                indicatorbackground=c.bg_input,
                indicatorforeground=c.accent_fg,
            )
            style.map(
                f"{prefix}TCheckbutton",
                background=[("active", bg_col)],
                foreground=[("disabled", c.text_disabled)],
                indicatorbackground=[("disabled", c.bg_elevated), ("selected", c.accent)],
            )

        if rad_layout is not None:
            style.layout(f"{prefix}TRadiobutton", rad_layout)
            style.configure(
                f"{prefix}TRadiobutton",
                background=bg_col,
                foreground=c.text_primary,
                font=f.ui,
                padding=(dp(2), dp(2)),
            )
            style.map(
                f"{prefix}TRadiobutton",
                background=[("active", bg_col)],
                foreground=[("disabled", c.text_disabled)],
            )
        else:
            style.configure(
                f"{prefix}TRadiobutton",
                background=bg_col,
                foreground=c.text_primary,
                font=f.ui,
                padding=(dp(2), dp(2)),
                indicatorsize=dp(14),
                indicatorbackground=c.bg_input,
                indicatorforeground=c.accent_fg,
            )
            style.map(
                f"{prefix}TRadiobutton",
                background=[("active", bg_col)],
                foreground=[("disabled", c.text_disabled)],
                indicatorbackground=[("disabled", c.bg_elevated), ("selected", c.accent)],
            )

    # 示波器 4 通道专属抗锯齿对勾复选框样式（选中颜色与曲线色一一对应）
    for idx, ch_color in enumerate(c.channel_colors):
        register_channel_check_style(root, idx, ch_color)

    # ---- 进度条滑块 Scale（用于波形回放时间轴，去老式蚀刻纹路） ----
    style.configure(
        "Horizontal.TScale",
        background=c.accent,
        troughcolor=c.bg_input,
        bordercolor=c.border,
        lightcolor=c.accent,
        darkcolor=c.accent,
        sliderlength=dp(20),
        sliderthickness=dp(14),
        arrowsize=dp(13),
        sliderrelief="flat",
        gripcount=0,
    )
    style.map(
        "Horizontal.TScale",
        background=[("disabled", c.led_off), ("pressed", c.accent_pressed), ("active", c.accent_hover)],
        bordercolor=[("disabled", c.border_faint), ("active", c.accent)],
        lightcolor=[("disabled", c.led_off), ("active", c.accent_hover)],
        darkcolor=[("disabled", c.led_off), ("active", c.accent_hover)],
    )

    # ---- 滚动条 Scrollbar ----
    for orient in ("Vertical", "Horizontal"):
        style.configure(
            f"{orient}.TScrollbar",
            background=c.border,
            troughcolor=c.bg_root,
            bordercolor=c.bg_root,
            arrowcolor=c.text_muted,
            lightcolor=c.border,
            darkcolor=c.border,
            width=dp(13),
            arrowsize=dp(12),
            gripcount=0,
        )
        style.map(
            f"{orient}.TScrollbar",
            background=[("active", c.border_strong), ("pressed", c.border_hover)],
            arrowcolor=[("active", c.text_primary)],
        )

    # ---- 分隔栏 PanedWindow / Separator（去老式蚀刻把手） ----
    style.configure("TPanedwindow", background=c.bg_root)
    style.configure(
        "Sash",
        sashthickness=dp(6),
        gripsize=0,
        sashrelief="flat",
        background=c.bg_root,
        bordercolor=c.bg_root,
        lightcolor=c.bg_root,
        darkcolor=c.bg_root,
    )
    style.configure("TSeparator", background=c.border)

    return style


class SectionCard(tk.Frame):
    """Anthropic 杂志编辑风现代卡片容器（取代老式蚀刻 TLabelframe，支持深浅色实时热切换）。"""

    def __init__(
        self,
        master: tk.Misc,
        title: str,
        *,
        accent_color: str = THEME.accent,
        eyebrow: str = "",
        body_padx: Optional[int] = None,
        body_pady: Optional[Tuple[int, int]] = None,
    ) -> None:
        super().__init__(
            master,
            bg=THEME.bg_card,
            highlightbackground=THEME.border,
            highlightcolor=THEME.border,
            highlightthickness=1,
            bd=0,
        )
        self._accent_color = accent_color

        # 标题栏
        self.header = tk.Frame(
            self,
            bg=THEME.bg_card,
            padx=dp(12),
            pady=dp(8),
        )
        self.header.pack(fill=tk.X)

        # 左侧小语义圆点
        dot_size = dp(8)
        self._dot_canvas = tk.Canvas(
            self.header,
            width=dot_size,
            height=dot_size,
            bg=THEME.bg_card,
            highlightthickness=0,
            bd=0,
        )
        self._dot_id = self._dot_canvas.create_oval(
            1, 1, dot_size - 1, dot_size - 1, fill=accent_color, outline="",
        )
        self._dot_canvas.pack(side=tk.LEFT, padx=(0, dp(7)))

        self.title_label = tk.Label(
            self.header,
            text=title,
            bg=THEME.bg_card,
            fg=THEME.text_primary,
            font=FONTS.title,
            anchor="w",
        )
        self.title_label.pack(side=tk.LEFT)

        self.eyebrow_label: Optional[tk.Label] = None
        if eyebrow:
            self.eyebrow_label = tk.Label(
                self.header,
                text=eyebrow.upper(),
                bg=THEME.bg_card,
                fg=THEME.text_muted,
                font=FONTS.eyebrow,
                anchor="e",
            )
            self.eyebrow_label.pack(side=tk.RIGHT)

        # 极轻 1px 水平发丝分割线
        self._divider = tk.Frame(self, bg=THEME.border_faint, height=1)
        self._divider.pack(fill=tk.X)

        # 卡片内容区
        px = dp(12) if body_padx is None else body_padx
        py = (dp(9), dp(11)) if body_pady is None else body_pady
        self.body = tk.Frame(self, bg=THEME.bg_card, padx=px, pady=0)
        self.body.pack(fill=tk.BOTH, expand=True, pady=py)

    def refresh_theme(self) -> None:
        """同步卡片表面、边框、分割线与标题文字到当前 `THEME`。"""
        self.configure(
            bg=THEME.bg_card,
            highlightbackground=THEME.border,
            highlightcolor=THEME.border,
        )
        self.header.configure(bg=THEME.bg_card)
        self._dot_canvas.configure(bg=THEME.bg_card)
        if self._accent_color in (PALETTE_LIGHT.purple, PALETTE_DARK.purple):
            self._accent_color = THEME.purple
            self._dot_canvas.itemconfigure(self._dot_id, fill=self._accent_color)
        self.title_label.configure(bg=THEME.bg_card, fg=THEME.text_primary)
        if self.eyebrow_label is not None:
            self.eyebrow_label.configure(bg=THEME.bg_card, fg=THEME.text_muted)
        self._divider.configure(bg=THEME.border_faint)
        self.body.configure(bg=THEME.bg_card)


class StatusLed(tk.Canvas):
    """DPI 自适应圆形 LED 状态指示灯（带柔和外环与高光点，支持深浅色实时热切换）。"""

    def __init__(
        self,
        master: tk.Misc,
        size: int = 16,
        bg: str = THEME.bg_input,
        initial_color: str = THEME.led_off,
        *,
        scaled: bool = True,
    ) -> None:
        px_size = dp(size) if scaled else int(size)
        super().__init__(
            master,
            width=px_size,
            height=px_size,
            bg=bg,
            highlightthickness=0,
            bd=0,
        )
        self._size = px_size
        self._lit: bool = False
        self._current_color: str = initial_color
        self._ring_color: Optional[str] = None
        pad = max(2, int(round(px_size * 0.16)))
        ring_w = max(1, int(round(METRICS.scale)))

        self._outer = self.create_oval(
            1, 1, px_size - 1, px_size - 1,
            fill=THEME.led_well,
            outline=THEME.led_ring,
            width=ring_w,
        )
        self._inner = self.create_oval(
            pad, pad, px_size - pad, px_size - pad,
            fill=initial_color,
            outline="",
        )
        hl = max(3, int(round(px_size * 0.22)))
        hl_off = pad + max(1, int(round(px_size * 0.09)))
        self._gloss = self.create_oval(
            hl_off, hl_off, hl_off + hl, hl_off + hl,
            fill=THEME.accent_fg,
            outline="",
            state="hidden",
        )
        self.set_color(initial_color, lit=False)

    def set_color(self, color: str, lit: bool = True, ring_color: Optional[str] = None) -> None:
        """更新指示灯颜色与发光高光状态。"""
        self._lit = bool(lit)
        self._current_color = color
        self._ring_color = ring_color
        self.itemconfigure(self._outer, fill=THEME.led_well)
        self.itemconfigure(self._inner, fill=color)
        self.itemconfigure(
            self._outer,
            outline=ring_color if ring_color else (color if lit else THEME.led_ring),
        )
        self.itemconfigure(self._gloss, state="normal" if lit else "hidden")

    def refresh_theme(self, bg: Optional[str] = None) -> None:
        """刷新深浅色下的灯座井底色、外环色与熄灭中性色。"""
        if bg is not None:
            self.configure(bg=bg)
        col = self._current_color
        if not self._lit or col in (PALETTE_LIGHT.led_off, PALETTE_DARK.led_off):
            col = THEME.led_off
        self.set_color(col, lit=self._lit, ring_color=self._ring_color)


class ScrollableSidebar(ttk.Frame):
    """DPI 自适应高度与宽度的左侧栏滚动容器。"""

    def __init__(
        self,
        master: tk.Misc,
        width: int = 376,
        *,
        max_width: Optional[int] = None,
        scaled: bool = True,
    ) -> None:
        super().__init__(master, style="TFrame")
        self._base_width = dp(width) if scaled else int(width)
        self._max_width = (dp(max_width) if (max_width is not None and scaled) else (max_width or dp(430)))
        self._current_width = self._base_width

        self._canvas = tk.Canvas(
            self,
            width=self._current_width,
            bg=THEME.bg_root,
            highlightthickness=0,
            bd=0,
        )
        self._vscroll = ttk.Scrollbar(
            self,
            orient=tk.VERTICAL,
            command=self._canvas.yview,
        )
        self._canvas.configure(yscrollcommand=self._vscroll.set)

        self.inner = ttk.Frame(self._canvas, style="TFrame")
        self._window_id = self._canvas.create_window((0, 0), window=self.inner, anchor="nw")

        self._canvas.grid(row=0, column=0, sticky="nsew")
        self._vscroll.grid(row=0, column=1, sticky="ns")
        self.grid_rowconfigure(0, weight=1)
        self.grid_columnconfigure(0, weight=1)

        self.inner.bind("<Configure>", self._on_inner_configure)
        self._canvas.bind("<Configure>", self._on_canvas_configure)

        self._canvas.bind("<Enter>", self._bind_wheel)
        self._canvas.bind("<Leave>", self._unbind_wheel)
        self.inner.bind("<Enter>", self._bind_wheel)
        self.inner.bind("<Leave>", self._unbind_wheel)

    def refresh_theme(self) -> None:
        """同步侧栏滚动画布背景色到当前 `THEME.bg_root`。"""
        self._canvas.configure(bg=THEME.bg_root)

    def fit_content_width(self) -> int:
        """在子控件构建完毕后校准侧栏宽度，确保 >= inner.winfo_reqwidth() 且不超上限。"""
        self.inner.update_idletasks()
        req_w = self.inner.winfo_reqwidth()
        target_w = max(self._base_width, min(self._max_width, req_w + dp(4)))
        if target_w != self._current_width:
            self._current_width = target_w
            self._canvas.configure(width=target_w)
            self._canvas.itemconfigure(self._window_id, width=target_w)
        return self._current_width

    def _on_inner_configure(self, _event: tk.Event) -> None:
        req_w = self.inner.winfo_reqwidth()
        if req_w > self._current_width and self._current_width < self._max_width:
            new_w = min(self._max_width, req_w + dp(2))
            self._current_width = new_w
            self._canvas.configure(width=new_w)
            self._canvas.itemconfigure(self._window_id, width=new_w)
        self._canvas.configure(scrollregion=self._canvas.bbox("all"))
        self._update_scrollbar_visibility()

    def _on_canvas_configure(self, event: tk.Event) -> None:
        self._canvas.itemconfigure(self._window_id, width=event.width)
        self._update_scrollbar_visibility()

    def _update_scrollbar_visibility(self) -> None:
        req_h = self.inner.winfo_reqheight()
        vis_h = self._canvas.winfo_height()
        if vis_h > 1 and req_h <= vis_h + 2:
            self._vscroll.grid_remove()
            self._canvas.yview_moveto(0.0)
        else:
            self._vscroll.grid()

    def _bind_wheel(self, _event: tk.Event) -> None:
        self._canvas.bind_all("<MouseWheel>", self._on_mousewheel)

    def _unbind_wheel(self, _event: tk.Event) -> None:
        self._canvas.unbind_all("<MouseWheel>")

    def _on_mousewheel(self, event: tk.Event) -> None:
        if self.inner.winfo_reqheight() <= self._canvas.winfo_height() + 2:
            return
        delta = -1 if event.delta > 0 else 1
        self._canvas.yview_scroll(delta, "units")


def refresh_widget_tree_theme(widget: tk.Misc) -> None:
    """递归刷新指定根组件及全部子组件树的主题配色（兜底清理所有原生 tk.* 控件残余色值）。"""
    refresh_fn = getattr(widget, "refresh_theme", None)
    if callable(refresh_fn):
        try:
            refresh_fn()
        except TypeError:
            pass

    for child in widget.winfo_children():
        refresh_widget_tree_theme(child)
