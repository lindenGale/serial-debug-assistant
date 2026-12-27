"""无损双模收发终端面板（RX 接收区 + TX 发送区，Anthropic 暖象牙编辑风 + 高 DPI 适配）。

严格落实官方避坑防线 3、4、5：
- 避坑 3（防高速流卡死与内存爆炸）：内部使用 `deque(maxlen=5000)` 缓存原始日志记录，
  UI 侧支持批量插入 (`append_records`) 并自动裁剪超出上限的历史显示行。
- 避坑 4（防 UTF-8 / GBK 中文跨包拆字乱码）：实时接收流使用 `IncrementalTextDecoder`
  按状态机跨分包解码；同时所有记录永久保留原始 `raw_bytes`，切换 UTF-8/GBK 时基于
  `raw_bytes` 全量无损重译。
- 避坑 5（防 HEX 与文本混淆及非法 HEX 发送）：`LogRecord.raw_bytes` 为唯一真源，
  文本/HEX 显示自由无损互切；发送区在 HEX 模式下实时调用 `validate_hex_string()`
  做严格正则校验，非法输入直接给出中文报错并阻止发送。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from pathlib import Path
import re
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from core.codec import (
    HexValidationError,
    IncrementalTextDecoder,
    format_hex,
    format_timestamp_ms,
    parse_hex_string,
    validate_hex_string,
)
from core.esp32_support import (
    ESP_AT_PRESET_SPECS,
    infer_esp_log_tag,
    parse_ansi_sgr_segments,
    strip_ansi_text,
)
from core.models import LedAction, LogRecord, TextEncoding
from core.protocol import build_led_ctrl_frame, build_ping_frame, parse_csv_line
from core.recorder import (
    SMART_FRAME_LINE_PREFIXES,
    SmartStreamTextFormatter,
    export_logs_csv,
    export_logs_txt,
    format_smart_text_bytes,
)
from ui.theme import (
    FONTS,
    METRICS,
    THEME,
    dp,
    dp_f,
    ensure_dpi_scaling,
)


# 仅用于 tk.Text 显示层的控制字符清洗映射表（绝不修改 LogRecord.raw_bytes 原始字节）：
# 将 0x00..0x1F（保留 \t=0x09、\n=0x0A、\r=0x0D）、0x7F 及 C1 控制字符替换为安全可见点 '·'，
# 防止波特率失配产生大量不可见控制字符时拖慢 Tk 文本排版引擎。
_DISPLAY_CONTROL_TRANS = str.maketrans(
    {
        **{c: "·" for c in range(0x00, 0x20) if c not in (0x09, 0x0A, 0x0D)},
        0x7F: "·",
        **{c: "·" for c in range(0x80, 0xA0)},
    }
)
_PLAIN_BINARY_CTRL_RE = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _sanitize_display_text(text: str) -> str:
    """清洗文本中的控制字符供终端安全显示（原始 raw_bytes 保持 100% 原样无损，且绝不允许 \\ufffd 进入 tk.Text）。"""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n").translate(_DISPLAY_CONTROL_TRANS)
    if "\ufffd" in cleaned:
        cleaned = cleaned.replace("\ufffd", "[HEX]")
    return cleaned


@dataclass
class QuickPreset:
    """快捷指令预设条目。"""

    label: str
    payload: str
    hex_mode: bool
    append_crlf: bool = False


class _PanelIconButton(tk.Canvas):
    """Vivado 风格高 DPI 矢量面板标题栏图标按钮（— 收起 / □ 最大化 / ↗ 浮出独立窗口）。"""

    def __init__(
        self,
        master: tk.Misc,
        *,
        icon_kind: str,
        tooltip: str,
        command: Callable[[], None],
        active: bool = False,
    ) -> None:
        self._btn_w = dp(24)
        self._btn_h = dp(22)
        super().__init__(
            master,
            width=self._btn_w,
            height=self._btn_h,
            bg=THEME.bg_card,
            highlightthickness=0,
            bd=0,
            cursor="hand2",
        )
        self._icon_kind = icon_kind
        self._tooltip_text = tooltip
        self._command = command
        self._active = bool(active)
        self._hovered = False
        self._pressed = False
        self._tip_after_id: Optional[str] = None
        self._tip_win: Optional[tk.Toplevel] = None

        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<ButtonPress-1>", self._on_press)
        self.bind("<ButtonRelease-1>", self._on_release)
        self.bind("<Destroy>", self._on_destroy, add="+")
        self._redraw()

    def set_icon(self, icon_kind: str, tooltip: str, *, active: bool = False) -> None:
        self._icon_kind = icon_kind
        self._tooltip_text = tooltip
        self._active = bool(active)
        self._redraw()

    def refresh_theme(self) -> None:
        self._redraw()

    def hide_tooltip(self) -> None:
        if self._tip_after_id is not None:
            try:
                self.after_cancel(self._tip_after_id)
            except Exception:
                pass
            self._tip_after_id = None
        if self._tip_win is not None:
            try:
                if self._tip_win.winfo_exists():
                    self._tip_win.destroy()
            except Exception:
                pass
            self._tip_win = None

    def _on_enter(self, _event: tk.Event) -> None:
        self._hovered = True
        self._redraw()
        self.hide_tooltip()
        try:
            self._tip_after_id = self.after(360, self._show_tooltip)
        except Exception:
            self._tip_after_id = None

    def _on_leave(self, _event: tk.Event) -> None:
        self._hovered = False
        self._pressed = False
        self.hide_tooltip()
        self._redraw()

    def _on_press(self, _event: tk.Event) -> None:
        self._pressed = True
        self.hide_tooltip()
        self._redraw()

    def _on_release(self, event: tk.Event) -> None:
        was_pressed = self._pressed
        self._pressed = False
        self._redraw()
        if was_pressed and 0 <= event.x <= self._btn_w and 0 <= event.y <= self._btn_h:
            self._command()

    def _on_destroy(self, event: tk.Event) -> None:
        if event.widget is self:
            self.hide_tooltip()

    def _show_tooltip(self) -> None:
        self._tip_after_id = None
        if not self._hovered or not self._tooltip_text:
            return
        try:
            if not self.winfo_exists() or not self.winfo_ismapped():
                return
            tip = tk.Toplevel(self)
            tip.withdraw()
            tip.overrideredirect(True)
            tip.configure(bg=THEME.border_strong)
            lbl = tk.Label(
                tip,
                text=self._tooltip_text,
                bg=THEME.bg_card,
                fg=THEME.text_primary,
                font=FONTS.small,
                padx=dp(7),
                pady=dp(3),
            )
            lbl.pack(padx=1, pady=1)
            tip.update_idletasks()
            tw = tip.winfo_reqwidth()
            th = tip.winfo_reqheight()
            rx = self.winfo_rootx() + self._btn_w - tw
            ry = self.winfo_rooty() + self._btn_h + dp(5)
            max_x = METRICS.work_x + METRICS.work_w - tw - dp(8)
            min_x = METRICS.work_x + dp(8)
            max_y = METRICS.work_y + METRICS.work_h - th - dp(8)
            rx = max(min_x, min(rx, max_x))
            if ry > max_y:
                ry = max(METRICS.work_y + dp(8), self.winfo_rooty() - th - dp(5))
            tip.geometry(f"+{int(rx)}+{int(ry)}")
            tip.deiconify()
            self._tip_win = tip
        except Exception:
            self.hide_tooltip()

    def _redraw(self) -> None:
        self.delete("all")
        self.configure(bg=THEME.bg_card)

        w = float(self._btn_w)
        h = float(self._btn_h)
        sw = max(1.5, dp_f(1.4))

        if self._pressed:
            bg_fill = THEME.accent_soft if self._active else THEME.border_faint
            border_col = THEME.accent if self._active else THEME.border_strong
            fg_col = THEME.accent if self._active else THEME.text_primary
        elif self._active:
            bg_fill = THEME.accent_soft
            border_col = THEME.accent if self._hovered else THEME.border_strong
            fg_col = THEME.accent
        elif self._hovered:
            bg_fill = THEME.bg_elevated
            border_col = THEME.border_strong
            fg_col = THEME.text_primary
        else:
            bg_fill = THEME.bg_card
            border_col = ""
            fg_col = THEME.text_secondary

        if bg_fill != THEME.bg_card or border_col:
            self.create_rectangle(
                1, 1, w - 2, h - 2,
                fill=bg_fill,
                outline=border_col if border_col else bg_fill,
                width=1,
            )

        kind = self._icon_kind
        if kind == "collapse":
            # — 收起横线
            y = h * 0.62
            self.create_line(
                w * 0.25, y, w * 0.75, y,
                fill=fg_col, width=sw, capstyle=tk.ROUND,
            )
        elif kind == "expand":
            # ⌃ 向上展开箭头（折叠态高亮提示）
            self.create_line(
                w * 0.26, h * 0.64, w * 0.50, h * 0.36, w * 0.74, h * 0.64,
                fill=fg_col, width=sw, capstyle=tk.ROUND, joinstyle=tk.ROUND,
            )
        elif kind == "maximize":
            # □ 最大化单框（带轻微顶标题条质感）
            x1, y1, x2, y2 = w * 0.25, h * 0.24, w * 0.75, h * 0.76
            self.create_rectangle(x1, y1, x2, y2, outline=fg_col, width=sw)
            self.create_line(x1, y1 + sw * 0.75, x2, y1 + sw * 0.75, fill=fg_col, width=max(1.0, sw * 0.85))
        elif kind == "restore":
            # ❐ 还原双叠框
            bx1, by1, bx2, by2 = w * 0.35, h * 0.20, w * 0.78, h * 0.63
            fx1, fy1, fx2, fy2 = w * 0.22, h * 0.35, w * 0.65, h * 0.78
            self.create_rectangle(bx1, by1, bx2, by2, outline=fg_col, width=sw)
            self.create_rectangle(fx1, fy1, fx2, fy2, fill=bg_fill, outline=fg_col, width=sw)
        elif kind == "float":
            # ↗ 浮出独立窗口（缺口方框 + 右上箭头）
            x1, y1, x2, y2 = w * 0.23, h * 0.28, w * 0.70, h * 0.77
            # 左侧、底边与半截顶/右边
            self.create_line(
                w * 0.48, y1, x1, y1, x1, y2, x2, y2, x2, h * 0.52,
                fill=fg_col, width=sw, capstyle=tk.ROUND, joinstyle=tk.MITER,
            )
            # 右上箭头轴 + 箭头两翼
            ax1, ay1 = w * 0.48, h * 0.52
            ax2, ay2 = w * 0.78, h * 0.22
            self.create_line(ax1, ay1, ax2, ay2, fill=fg_col, width=sw, capstyle=tk.ROUND)
            self.create_line(
                w * 0.58, ay2, ax2, ay2, ax2, h * 0.42,
                fill=fg_col, width=sw, capstyle=tk.ROUND, joinstyle=tk.MITER,
            )
        elif kind == "dock":
            # ↙ 停靠回主窗口（外框 + 指向左下停靠箭头）
            x1, y1, x2, y2 = w * 0.23, h * 0.23, w * 0.77, h * 0.77
            self.create_line(
                w * 0.52, y1, x1, y1, x1, y2, x2, y2, x2, h * 0.48,
                fill=fg_col, width=sw, capstyle=tk.ROUND, joinstyle=tk.MITER,
            )
            ax1, ay1 = w * 0.78, h * 0.22
            ax2, ay2 = w * 0.46, h * 0.54
            self.create_line(ax1, ay1, ax2, ay2, fill=fg_col, width=sw, capstyle=tk.ROUND)
            self.create_line(
                ax2, h * 0.34, ax2, ay2, w * 0.66, ay2,
                fill=fg_col, width=sw, capstyle=tk.ROUND, joinstyle=tk.MITER,
            )


class TerminalPanel(ttk.Frame):
    """右侧下方收发数据终端：无损 RX 显示/导出 + 严格校验 TX/定时发送/快捷预设。"""

    MAX_RECORDS = 100_000
    MAX_RECORD_BYTES = 32 * 1024 * 1024
    MAX_DISPLAY_ENTRIES = 5000
    MAX_TEXT_LINES = 5200
    TRIM_TARGET_LINES = 5000
    MAX_RX_LINE_CHARS = 120   # 单行显示软上限，防止无换行乱码流撑爆 tk.Text 单行排版导致界面卡顿
    HEX_BYTES_PER_LINE = 64   # HEX 模式下超大单包自动折行阈值
    MIN_TIMER_MS = 20
    MAX_TIMER_MS = 3_600_000
    TIMER_TIMEOUT_BACKOFF_MS = 400  # WRITE_TIMEOUT 时临时退避间隔，防止高频定时发送锁死主线程

    RX_RATE_LABEL_5HZ = "5 Hz"
    RX_RATE_LABEL_FULL = "全速"

    DIR_FILTER_OPTIONS: Tuple[Tuple[str, str], ...] = (
        ("全部", "all"),
        ("仅RX", "rx"),
        ("仅TX", "tx"),
    )
    MAX_SEARCH_MATCHES = 2000
    SEARCH_DEBOUNCE_MS = 150

    _SENSOR_FRAME_PREFIX = "[传感器帧"
    _INTERACTIVE_RX_PREFIXES: Tuple[str, ...] = (
        "[LED",
        "[PING",
        "[PONG",
        "[MCU日志",
        "[采样率设置帧",
        "[CRC校验错帧",
        "[二进制协议帧",
        "[异常乱码",
    )

    def __init__(
        self,
        master: tk.Misc,
        *,
        on_send_text: Callable[[str, TextEncoding, bool], bool],
        on_send_hex: Callable[[str], bool],
        on_encoding_change: Optional[Callable[[TextEncoding], None]] = None,
        on_status: Optional[Callable[[str], None]] = None,
        on_rx_rate_mode_change: Optional[Callable[[bool], None]] = None,
        default_rx_sample_5hz: bool = True,
        rx_display_hz: Optional[float] = None,
        default_dir_filter: str = "all",
        on_dir_filter_change: Optional[Callable[[str], None]] = None,
        on_presets_changed: Optional[Callable[[List[Dict[str, Any]]], None]] = None,
        on_collapse_toggle: Optional[Callable[[], None]] = None,
        on_maximize_toggle: Optional[Callable[[], None]] = None,
        on_float_toggle: Optional[Callable[[], None]] = None,
        is_floating: bool = False,
    ) -> None:
        ensure_dpi_scaling(master)
        super().__init__(master, style="TFrame")

        self._on_send_text = on_send_text
        self._on_send_hex = on_send_hex
        self._on_encoding_change = on_encoding_change
        self._on_status = on_status
        self._on_rx_rate_mode_change = on_rx_rate_mode_change
        self._on_dir_filter_change = on_dir_filter_change
        self._on_presets_changed = on_presets_changed
        self._on_collapse_toggle = on_collapse_toggle
        self._on_maximize_toggle = on_maximize_toggle
        self._on_float_toggle = on_float_toggle

        # 采样模式与 Vivado 风格面板状态（rx_display_hz=None 表示不限频，兼容独立单测 T19）
        self._rx_rate_5hz: bool = bool(default_rx_sample_5hz)
        self._syncing_rx_rate: bool = False
        self._rx_display_hz: Optional[float] = (
            float(rx_display_hz)
            if (rx_display_hz is not None and float(rx_display_hz) > 0.0)
            else None
        )
        self._rx_display_interval_s: float = (
            (1.0 / self._rx_display_hz) if self._rx_display_hz else 0.0
        )
        self._last_rx_display_t: float = 0.0
        self._pending_rx_display_entry: Optional[Tuple[LogRecord, Optional[str], bool]] = None

        self._collapsed: bool = False
        self._maximized: bool = False
        self._floating: bool = bool(is_floating)

        # 方向过滤状态（"all" | "rx" | "tx"）
        self._dir_label_to_mode: Dict[str, str] = {lbl: m for lbl, m in self.DIR_FILTER_OPTIONS}
        self._dir_mode_to_label: Dict[str, str] = {m: lbl for lbl, m in self.DIR_FILTER_OPTIONS}
        self._dir_filter: str = self._normalize_dir_filter(default_dir_filter)
        self._syncing_dir_filter: bool = False

        # 关键字搜索状态
        self._search_matches: List[Tuple[str, str]] = []
        self._search_current_idx: int = -1
        self._search_truncated: bool = False
        self._search_entry_focused: bool = False
        self._search_debounce_after_id: Optional[str] = None
        self._suppress_search_debounce: bool = False
        self._last_rendered_search_query: str = ""
        self._last_full_render_seq: int = 0
        self._has_unrendered_records: bool = False
        self._in_rerender: bool = False

        # 唯一真源：高容量 100% 无损会话缓存（上限 100,000 条 / 32 MB），严格只存 LogRecord
        self._records: deque[LogRecord] = deque()
        self._record_seqs: deque[int] = deque()
        self._total_record_bytes: int = 0
        # [SYS] 系统消息独立时序队列（与 _record_seqs 共享单调递增序号，重渲染按时序无损归并）
        self._sys_entries: deque[Tuple[int, float, str, str]] = deque(maxlen=self.MAX_DISPLAY_ENTRIES)
        self._event_seq: int = 0
        self._paused_dirty: bool = False
        self._encoding: TextEncoding = TextEncoding.UTF8
        self._rx_decoder: SmartStreamTextFormatter = SmartStreamTextFormatter(
            self._encoding,
            preserve_ansi=True,
        )
        self._rx_ansi_tag: str = "rx_body"
        self._rx_inferred_line_tag: Optional[str] = None
        self._rx_line_open: bool = False
        self._rx_line_len: int = 0

        # 连接与定时发送状态
        self._connected: bool = False
        self._timer_after_id: Optional[str] = None
        self._timer_backoff_active: bool = False
        self._last_timer_delay_ms: int = 0
        self._hex_valid: bool = True
        self._tx_focused: bool = False
        self._exporting: bool = False

        # 使用冻结协议函数动态构造黄金指令预设（杜绝手算 CRC 出错）
        self._presets: List[QuickPreset] = [
            QuickPreset("LED开", format_hex(build_led_ctrl_frame(LedAction.ON, 0)), hex_mode=True),
            QuickPreset("LED关", format_hex(build_led_ctrl_frame(LedAction.OFF, 0)), hex_mode=True),
            QuickPreset("LED闪烁", format_hex(build_led_ctrl_frame(LedAction.BLINK, 500)), hex_mode=True),
            QuickPreset("PING帧", format_hex(build_ping_frame(0x12345678)), hex_mode=True),
            QuickPreset("CSV示例", "25.50,3.30,1200.0,-1.25", hex_mode=False, append_crlf=True),
            QuickPreset("中文测试", "你好，电赛研习社 L1-PC-024！", hex_mode=False, append_crlf=True),
        ]
        self._custom_presets: List[QuickPreset] = [
            QuickPreset("自定义1", "AT+INFO?", hex_mode=False, append_crlf=True),
            QuickPreset("自定义2", "AA 55 10 02 4F 4B DF 0D 0A", hex_mode=True),
        ]
        self._custom_slot_cursor = 0

        # 外层编辑风卡片框（#FAF9F5 + 1px #D1CFC5 发丝边框）
        self.grid_columnconfigure(0, weight=1)
        self.grid_rowconfigure(0, weight=1)

        self._card = tk.Frame(
            self,
            bg=THEME.bg_card,
            highlightbackground=THEME.border,
            highlightcolor=THEME.border,
            highlightthickness=1,
            bd=0,
        )
        self._card.grid(row=0, column=0, sticky="nsew")
        self._card.grid_columnconfigure(0, weight=1)
        self._card.grid_rowconfigure(6, weight=1)

        self._build_rx_toolbar()
        self._build_search_bar()
        self._build_rx_view()
        self._build_tx_area()

        self.set_panel_window_state(
            collapsed=False,
            maximized=False,
            floating=self._floating,
        )
        self.bind("<Destroy>", self._on_terminal_destroy, add="+")
        self._validate_tx_input()

    # ------------------------------------------------------------------
    # UI 构建
    # ------------------------------------------------------------------
    def _build_rx_toolbar(self) -> None:
        # Row 0: 标题栏（左：指示点 + 标题 + 条数 + 采样率选择；右：Vivado 风格 3 态窗控 — / □ / ↗）
        title_bar = ttk.Frame(self._card, style="Card.TFrame", padding=(dp(10), dp(4)))
        self._title_bar = title_bar
        title_bar.grid(row=0, column=0, sticky="ew")

        dot_s = dp(8)
        self._rx_dot = tk.Canvas(
            title_bar,
            width=dot_s,
            height=dot_s,
            bg=THEME.bg_card,
            highlightthickness=0,
            bd=0,
        )
        self._rx_dot_id = self._rx_dot.create_oval(
            1, 1, dot_s - 1, dot_s - 1, fill=THEME.sky, outline="",
        )
        self._rx_dot.pack(side=tk.LEFT, padx=(0, dp(7)))

        ttk.Label(
            title_bar,
            text="收发数据终端",
            style="CardTitle.TLabel",
        ).pack(side=tk.LEFT, padx=(0, dp(8)))

        self._rec_count_lbl = ttk.Label(
            title_bar,
            text="0 条",
            style="CardMuted.TLabel",
            font=FONTS.small,
        )
        self._rec_count_lbl.pack(side=tk.LEFT, padx=(0, dp(10)))

        # 竖向分隔发丝线
        self._title_vdiv = tk.Frame(title_bar, bg=THEME.border_faint, width=1, height=dp(14))
        self._title_vdiv.pack(side=tk.LEFT, padx=(0, dp(10)))

        # 采样频率选择：5 Hz（1秒采集5次，默认）/ 全速
        ttk.Label(title_bar, text="采样:", style="CardMuted.TLabel").pack(side=tk.LEFT)
        self._rx_rate_var = tk.StringVar(
            value=self.RX_RATE_LABEL_5HZ if self._rx_rate_5hz else self.RX_RATE_LABEL_FULL
        )
        self._rx_rate_combo = ttk.Combobox(
            title_bar,
            textvariable=self._rx_rate_var,
            values=[self.RX_RATE_LABEL_5HZ, self.RX_RATE_LABEL_FULL],
            state="readonly",
            width=5,
            font=FONTS.small,
        )
        self._rx_rate_combo.pack(side=tk.LEFT, padx=(dp(4), dp(8)))
        self._rx_rate_combo.bind("<<ComboboxSelected>>", self._on_rx_rate_selected)

        # 右上角 Vivado 风格 3 按钮（从左到右：— 收起/展开 | □ 最大化/还原 | ↗ 浮出独立窗口/停靠）
        self._btn_float = _PanelIconButton(
            title_bar,
            icon_kind="dock" if self._floating else "float",
            tooltip="停靠回主窗口" if self._floating else "浮出为独立窗口",
            command=self._handle_float_click,
            active=self._floating,
        )
        self._btn_float.pack(side=tk.RIGHT, padx=(dp(3), 0))

        self._btn_maximize = _PanelIconButton(
            title_bar,
            icon_kind="maximize",
            tooltip="最大化展开终端",
            command=self._handle_maximize_click,
            active=False,
        )
        self._btn_maximize.pack(side=tk.RIGHT, padx=dp(3))

        self._btn_collapse = _PanelIconButton(
            title_bar,
            icon_kind="collapse",
            tooltip="收起终端面板",
            command=self._handle_collapse_click,
            active=False,
        )
        self._btn_collapse.pack(side=tk.RIGHT, padx=(0, dp(3)))

        self._panel_icon_btns: List[_PanelIconButton] = [
            self._btn_collapse,
            self._btn_maximize,
            self._btn_float,
        ]

        # Row 1: 标题栏底部分割发丝线
        self._div_rx_top = tk.Frame(self._card, bg=THEME.border_faint, height=1)
        self._div_rx_top.grid(row=1, column=0, sticky="ew")

        # Row 2: RX 显示模式、编码、滚屏开关与清空/导出工具条（折叠态自动隐藏，确保 200% DPI 零裁切）
        ctrl_bar = ttk.Frame(self._card, style="Card.TFrame", padding=(dp(10), dp(3)))
        self._rx_ctrl_bar = ctrl_bar
        ctrl_bar.grid(row=2, column=0, sticky="ew")

        # 显示模式：文本 / HEX（基于 raw_bytes 无损切换）
        self._rx_mode_var = tk.StringVar(value="text")
        ttk.Radiobutton(
            ctrl_bar,
            text="文本",
            value="text",
            variable=self._rx_mode_var,
            style="Card.TRadiobutton",
            command=self._rerender_all_records,
        ).pack(side=tk.LEFT, padx=(0, dp(3)))
        ttk.Radiobutton(
            ctrl_bar,
            text="HEX",
            value="hex",
            variable=self._rx_mode_var,
            style="Card.TRadiobutton",
            command=self._rerender_all_records,
        ).pack(side=tk.LEFT, padx=(dp(3), dp(10)))

        # 编码切换：UTF-8 / GBK
        ttk.Label(ctrl_bar, text="编码:", style="CardMuted.TLabel").pack(side=tk.LEFT)
        self._enc_var = tk.StringVar(value="UTF-8")
        self._enc_combo = ttk.Combobox(
            ctrl_bar,
            textvariable=self._enc_var,
            values=["UTF-8", "GBK"],
            state="readonly",
            width=6,
            font=FONTS.small,
        )
        self._enc_combo.pack(side=tk.LEFT, padx=(dp(4), dp(10)))
        self._enc_combo.bind("<<ComboboxSelected>>", self._on_encoding_selected)

        # 方向过滤：全部 / 仅RX / 仅TX（取代旧 显示TX 复选框）
        ttk.Label(ctrl_bar, text="方向:", style="CardMuted.TLabel").pack(side=tk.LEFT, padx=(dp(2), 0))
        self._dir_filter_var = tk.StringVar(value=self._dir_mode_to_label[self._dir_filter])
        self._dir_filter_combo = ttk.Combobox(
            ctrl_bar,
            textvariable=self._dir_filter_var,
            values=[lbl for lbl, _ in self.DIR_FILTER_OPTIONS],
            state="readonly",
            width=5,
            font=FONTS.small,
        )
        self._dir_filter_combo.pack(side=tk.LEFT, padx=(dp(4), dp(8)))
        self._dir_filter_combo.bind("<<ComboboxSelected>>", self._on_dir_filter_selected)

        # 显示开关：毫秒时间戳 / 暂停滚屏
        self._show_ts_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            ctrl_bar,
            text="毫秒时间戳",
            variable=self._show_ts_var,
            style="Card.TCheckbutton",
            command=self._rerender_all_records,
        ).pack(side=tk.LEFT, padx=dp(3))

        self._pause_scroll_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            ctrl_bar,
            text="暂停滚屏",
            variable=self._pause_scroll_var,
            style="Card.TCheckbutton",
            command=self._on_pause_scroll_toggled,
        ).pack(side=tk.LEFT, padx=dp(3))

        # 右侧清空与导出按钮
        self._export_csv_btn = ttk.Button(
            ctrl_bar,
            text="导出 CSV",
            style="Tool.TButton",
            command=self._on_export_csv,
        )
        self._export_csv_btn.pack(side=tk.RIGHT, padx=(dp(3), 0))
        self._export_txt_btn = ttk.Button(
            ctrl_bar,
            text="导出 TXT",
            style="Tool.TButton",
            command=self._on_export_txt,
        )
        self._export_txt_btn.pack(side=tk.RIGHT, padx=dp(3))
        ttk.Button(
            ctrl_bar,
            text="清空",
            style="Tool.TButton",
            command=self.clear_rx,
        ).pack(side=tk.RIGHT, padx=dp(3))

        # Row 3: 控制条底部分割发丝线
        self._div_rx_ctrl = tk.Frame(self._card, bg=THEME.border_faint, height=1)
        self._div_rx_ctrl.grid(row=3, column=0, sticky="ew")

    def _build_search_bar(self) -> None:
        # Row 4: 紧凑关键字搜索条（高 DPI 0 裁切，支持 Ctrl+F 快速聚焦、上下跳转与匹配计数）
        bar = ttk.Frame(self._card, style="Soft.TFrame", padding=(dp(10), dp(2)))
        self._search_bar = bar
        bar.grid(row=4, column=0, sticky="ew")

        ttk.Label(bar, text="查找:", style="SoftMuted.TLabel").pack(side=tk.LEFT, padx=(0, dp(4)))

        self._search_var = tk.StringVar(value="")
        self._search_entry = ttk.Entry(
            bar,
            textvariable=self._search_var,
            width=22,
            font=FONTS.small,
        )
        self._search_entry.pack(side=tk.LEFT, padx=(0, dp(4)))

        self._search_placeholder = tk.Label(
            self._search_entry,
            text="搜索关键字…",
            bg=THEME.bg_input,
            fg=THEME.text_muted,
            font=FONTS.small,
            cursor="xterm",
        )
        self._search_placeholder.bind("<Button-1>", lambda _e: self.focus_search())
        self._search_entry.bind("<FocusIn>", self._on_search_focus_in)
        self._search_entry.bind("<FocusOut>", self._on_search_focus_out)
        self._search_entry.bind("<Return>", self._on_search_enter)
        self._search_entry.bind("<Shift-Return>", self._on_search_shift_enter)
        self._search_entry.bind("<Escape>", self._on_search_escape)
        self._search_var.trace_add("write", self._on_search_var_changed)
        self._sync_search_placeholder()

        self._search_prev_btn = ttk.Button(
            bar,
            text="上一个",
            style="Tool.TButton",
            command=self.find_prev_match,
        )
        self._search_prev_btn.pack(side=tk.LEFT, padx=dp(2))

        self._search_next_btn = ttk.Button(
            bar,
            text="下一个",
            style="Tool.TButton",
            command=self.find_next_match,
        )
        self._search_next_btn.pack(side=tk.LEFT, padx=dp(2))

        self._search_count_lbl = ttk.Label(
            bar,
            text="0/0",
            style="SoftMuted.TLabel",
            font=FONTS.small,
            width=8,
            anchor="center",
        )
        self._search_count_lbl.pack(side=tk.LEFT, padx=(dp(4), dp(4)))

        self._search_clear_btn = ttk.Button(
            bar,
            text="清除",
            style="Tool.TButton",
            command=self.clear_search,
        )
        self._search_clear_btn.pack(side=tk.LEFT, padx=dp(2))

        ttk.Label(
            bar,
            text="Ctrl+F 定位搜索",
            style="SoftMuted.TLabel",
            font=FONTS.small,
        ).pack(side=tk.RIGHT)

        # Row 5: 搜索条底部分割发丝线
        self._div_search = tk.Frame(self._card, bg=THEME.border_faint, height=1)
        self._div_search.grid(row=5, column=0, sticky="ew")

    def _build_rx_view(self) -> None:
        wrap = tk.Frame(self._card, bg=THEME.border, padx=1, pady=1)
        self._rx_wrap = wrap
        wrap.grid(row=6, column=0, sticky="nsew", padx=dp(10), pady=(dp(4), dp(4)))
        wrap.grid_rowconfigure(0, weight=1)
        wrap.grid_columnconfigure(0, weight=1)

        self._rx_text = tk.Text(
            wrap,
            bg=THEME.bg_input,
            fg=THEME.text_primary,
            insertbackground=THEME.accent,
            selectbackground=THEME.selection_bg,
            selectforeground=THEME.text_primary,
            font=FONTS.ui,
            wrap=tk.WORD,
            state="disabled",
            bd=0,
            highlightthickness=0,
            padx=dp(10),
            pady=dp(7),
            spacing1=dp(2),
            spacing3=dp(2),
            height=4,
        )
        self._rx_text.grid(row=0, column=0, sticky="nsew")
        self._rx_text.bind("<Control-f>", self._on_ctrl_f)
        self._rx_text.bind("<Control-F>", self._on_ctrl_f)

        vscroll = ttk.Scrollbar(wrap, orient=tk.VERTICAL, command=self._rx_text.yview)
        vscroll.grid(row=0, column=1, sticky="ns")
        self._rx_text.configure(yscrollcommand=vscroll.set)

        self._configure_rx_text_tags()

    def _configure_rx_text_tags(self) -> None:
        """按当前深浅色主题配置终端文本语义高亮标签（全部使用纯无衬线体）。"""
        self._rx_text.tag_configure("ts", foreground=THEME.text_muted)
        self._rx_text.tag_configure(
            "rx_dir",
            foreground=THEME.accent if THEME.is_dark else THEME.accent_hover,
            font=FONTS.ui_medium,
        )
        self._rx_text.tag_configure("tx_dir", foreground=THEME.success_text, font=FONTS.ui_medium)
        self._rx_text.tag_configure("rx_body", foreground=THEME.text_primary)
        self._rx_text.tag_configure("tx_body", foreground=THEME.tx_body_text)
        self._rx_text.tag_configure("hex_body", foreground=THEME.sky_text)
        self._rx_text.tag_configure("sys_info", foreground=THEME.text_muted)
        self._rx_text.tag_configure("sys_warn", foreground=THEME.warning, font=FONTS.ui_medium)
        self._rx_text.tag_configure("sys_err", foreground=THEME.danger, font=FONTS.ui_medium)

        # ESP-IDF ANSI SGR 与日志等级语义配色标签（严格保持纯无衬线字体）
        warn_col = "#E0A458" if THEME.is_dark else THEME.warning
        cyan_col = "#6FB8B5" if THEME.is_dark else "#2E7D7B"
        self._rx_text.tag_configure("ansi_red", foreground=THEME.danger)
        self._rx_text.tag_configure("ansi_green", foreground=THEME.success_text)
        self._rx_text.tag_configure("ansi_yellow", foreground=warn_col)
        self._rx_text.tag_configure("ansi_blue", foreground=THEME.sky_text)
        self._rx_text.tag_configure("ansi_magenta", foreground=THEME.purple_text)
        self._rx_text.tag_configure("ansi_cyan", foreground=cyan_col)
        self._rx_text.tag_configure("ansi_muted", foreground=THEME.text_muted)
        self._rx_text.tag_configure("ansi_bold", foreground=THEME.text_primary, font=FONTS.ui_medium)
        self._rx_text.tag_configure("esp_err", foreground=THEME.danger, font=FONTS.ui_medium)
        self._rx_text.tag_configure("esp_warn", foreground=warn_col, font=FONTS.ui_medium)
        self._rx_text.tag_configure("esp_info", foreground=THEME.success_text)
        self._rx_text.tag_configure("esp_debug", foreground=THEME.sky_text)
        self._rx_text.tag_configure("esp_verbose", foreground=THEME.text_muted)
        self._rx_text.tag_configure("esp_boot", foreground=THEME.purple_text, font=FONTS.ui_medium)

        search_hit_bg = "#4A3528" if THEME.is_dark else "#EFE0C8"
        self._rx_text.tag_configure(
            "search_hit",
            background=search_hit_bg,
            foreground=THEME.text_primary,
        )
        self._rx_text.tag_configure(
            "search_cur",
            background="#D97757",
            foreground="#FAF9F5",
        )
        self._rx_text.tag_raise("search_hit")
        self._rx_text.tag_raise("search_cur")

    def _build_tx_area(self) -> None:
        self._div_tx_top = tk.Frame(self._card, bg=THEME.border_faint, height=1)
        self._div_tx_top.grid(row=7, column=0, sticky="ew")

        tx_card = ttk.Frame(self._card, style="Card.TFrame", padding=(dp(10), dp(5), dp(10), dp(6)))
        self._tx_card = tx_card
        tx_card.grid(row=8, column=0, sticky="ew")
        tx_card.grid_columnconfigure(0, weight=1)

        # 第 0 行：快捷指令预设条（自适应 DPI 流式多行换行，防止高分屏裁切/溢出）
        preset_bar = ttk.Frame(tx_card, style="Card.TFrame")
        self._preset_bar = preset_bar
        preset_bar.grid(row=0, column=0, sticky="ew", pady=(0, dp(4)))
        preset_bar.grid_propagate(False)
        preset_bar.pack_propagate(False)

        preset_title_lbl = ttk.Label(preset_bar, text="快捷预设:", style="CardMuted.TLabel")
        self._preset_flow_items: List[tk.Widget] = [preset_title_lbl]
        for preset in self._presets:
            btn = ttk.Button(
                preset_bar,
                text=preset.label,
                style="Preset.TButton",
                command=lambda p=preset: self._apply_preset(p),
            )
            self._preset_flow_items.append(btn)

        # 2 个自定义预设槽位 + ESP-AT 指令集菜单 + 保存按钮
        self._custom_btns: List[ttk.Button] = []
        for idx, cp in enumerate(self._custom_presets):
            btn = ttk.Button(
                preset_bar,
                text=cp.label,
                style="Tool.TButton",
                command=lambda i=idx: self._apply_preset(self._custom_presets[i]),
            )
            self._custom_btns.append(btn)
            self._preset_flow_items.append(btn)

        self._esp_at_presets: List[QuickPreset] = [
            QuickPreset(lbl, payload, hm, crlf)
            for lbl, payload, hm, crlf in ESP_AT_PRESET_SPECS
        ]
        self._esp_at_btn = ttk.Menubutton(
            preset_bar,
            text="ESP-AT",
            style="Tool.TMenubutton",
        )
        self._esp_at_menu = tk.Menu(
            self._esp_at_btn,
            tearoff=0,
            bg=THEME.bg_card,
            fg=THEME.text_primary,
            activebackground=THEME.accent_soft,
            activeforeground=THEME.text_primary,
            font=FONTS.small,
            bd=1,
        )
        for idx, at_preset in enumerate(self._esp_at_presets):
            self._esp_at_menu.add_command(
                label=at_preset.label,
                command=lambda i=idx: self.apply_esp_at_preset(i),
            )
        self._esp_at_btn.configure(menu=self._esp_at_menu)
        self._preset_flow_items.append(self._esp_at_btn)

        self._save_preset_btn = ttk.Button(
            preset_bar,
            text="+ 存为预设",
            style="Tool.TButton",
            command=self._save_current_as_custom_preset,
        )
        self._preset_flow_items.append(self._save_preset_btn)
        self._last_preset_wrap_w: int = 0
        preset_bar.bind("<Configure>", lambda e: self._relayout_preset_bar(e.width))
        self._relayout_preset_bar(force=True)

        # 第 1 行：TX 模式、追加 \r\n、定时发送与实时 HEX 校验状态
        ctrl_bar = ttk.Frame(tx_card, style="Card.TFrame")
        ctrl_bar.grid(row=1, column=0, sticky="ew", pady=(0, dp(4)))

        self._tx_mode_var = tk.StringVar(value="text")
        ttk.Radiobutton(
            ctrl_bar,
            text="文本发送",
            value="text",
            variable=self._tx_mode_var,
            style="Card.TRadiobutton",
            command=self._on_tx_mode_change,
        ).pack(side=tk.LEFT, padx=(0, dp(6)))
        ttk.Radiobutton(
            ctrl_bar,
            text="HEX发送",
            value="hex",
            variable=self._tx_mode_var,
            style="Card.TRadiobutton",
            command=self._on_tx_mode_change,
        ).pack(side=tk.LEFT, padx=(0, dp(10)))

        self._crlf_var = tk.BooleanVar(value=True)
        self._crlf_chk = ttk.Checkbutton(
            ctrl_bar,
            text="追加 \\r\\n",
            variable=self._crlf_var,
            style="Card.TCheckbutton",
        )
        self._crlf_chk.pack(side=tk.LEFT, padx=(0, dp(12)))

        # 定时发送控件
        self._timer_var = tk.BooleanVar(value=False)
        self._timer_chk = ttk.Checkbutton(
            ctrl_bar,
            text="定时发送",
            variable=self._timer_var,
            style="Card.TCheckbutton",
            command=self._on_timer_toggle,
        )
        self._timer_chk.pack(side=tk.LEFT, padx=(0, dp(6)))

        self._timer_ms_var = tk.StringVar(value="1000")
        self._timer_spin = ttk.Spinbox(
            ctrl_bar,
            from_=self.MIN_TIMER_MS,
            to=60000,
            increment=100,
            textvariable=self._timer_ms_var,
            width=6,
            font=FONTS.small,
        )
        self._timer_spin.pack(side=tk.LEFT, padx=(0, dp(4)))
        ttk.Label(ctrl_bar, text="ms", style="CardMuted.TLabel").pack(side=tk.LEFT, padx=(0, dp(10)))

        # 实时 HEX / 文本校验提示标签
        self._validation_lbl = ttk.Label(
            ctrl_bar,
            text="",
            style="CardMuted.TLabel",
            font=FONTS.small,
        )
        self._validation_lbl.pack(side=tk.RIGHT, padx=(dp(6), 0))

        # 第 2 行：TX 输入框（带焦点陶土边框反馈）+ 主发送按钮
        input_row = ttk.Frame(tx_card, style="Card.TFrame")
        input_row.grid(row=2, column=0, sticky="ew")
        input_row.grid_columnconfigure(0, weight=1)

        self._tx_border = tk.Frame(input_row, bg=THEME.border, padx=1, pady=1)
        self._tx_border.grid(row=0, column=0, sticky="nsew", padx=(0, dp(8)))
        self._tx_border.grid_columnconfigure(0, weight=1)

        self._tx_input = tk.Text(
            self._tx_border,
            bg=THEME.bg_input,
            fg=THEME.text_primary,
            insertbackground=THEME.accent,
            selectbackground=THEME.selection_bg,
            selectforeground=THEME.text_primary,
            font=FONTS.ui,
            height=2,
            wrap=tk.WORD,
            bd=0,
            highlightthickness=0,
            padx=dp(9),
            pady=dp(3),
            spacing1=dp(1),
            spacing3=dp(1),
        )
        self._tx_input.grid(row=0, column=0, sticky="nsew")
        self._tx_input.bind("<KeyRelease>", lambda _e: self._validate_tx_input())
        self._tx_input.bind("<Control-Return>", self._on_ctrl_enter)
        self._tx_input.bind("<Control-f>", self._on_ctrl_f)
        self._tx_input.bind("<Control-F>", self._on_ctrl_f)
        self._tx_input.bind("<FocusIn>", self._on_tx_focus_in)
        self._tx_input.bind("<FocusOut>", self._on_tx_focus_out)

        self._send_btn = ttk.Button(
            input_row,
            text="发送\nCtrl+Enter",
            style="Primary.TButton",
            command=self._on_send_click,
        )
        self._send_btn.grid(row=0, column=1, sticky="ns")

    def _on_tx_focus_in(self, _event: tk.Event) -> None:
        self._tx_focused = True
        self._tx_border.configure(bg=THEME.accent)

    def _on_tx_focus_out(self, _event: tk.Event) -> None:
        self._tx_focused = False
        self._tx_border.configure(bg=THEME.border)

    def _relayout_preset_bar(
        self,
        avail_w: Optional[int] = None,
        *,
        force: bool = False,
    ) -> None:
        """按可用宽度流式换行排布快捷预设按钮，防止高 DPI (150%/200%) 下水平溢出裁切。"""
        if not hasattr(self, "_preset_bar") or not self._preset_flow_items:
            return
        try:
            if not self._preset_bar.winfo_exists():
                return
            w = (
                int(avail_w)
                if (avail_w is not None and int(avail_w) > 1)
                else int(self._preset_bar.winfo_width())
            )
        except tk.TclError:
            return
        if w <= 1:
            w = dp(900)
        if not force and abs(w - self._last_preset_wrap_w) < 2:
            return
        self._last_preset_wrap_w = w

        gap_x = dp(4)
        gap_y = dp(4)
        rows: List[List[Tuple[tk.Widget, int, int]]] = [[]]
        cur_x = 0
        try:
            for item in self._preset_flow_items:
                rw = max(1, int(item.winfo_reqwidth()))
                rh = max(1, int(item.winfo_reqheight()))
                needed = rw if not rows[-1] else (cur_x + gap_x + rw)
                if rows[-1] and needed > w:
                    rows.append([(item, rw, rh)])
                    cur_x = rw
                else:
                    rows[-1].append((item, rw, rh))
                    cur_x = needed

            y = 0
            for row_idx, row in enumerate(rows):
                row_h = max(rh for _it, _rw, rh in row)
                x = 0
                for col_idx, (item, rw, rh) in enumerate(row):
                    is_last_save = (
                        row_idx == len(rows) - 1
                        and col_idx == len(row) - 1
                        and item is self._save_preset_btn
                    )
                    if is_last_save and x > 0 and (w - rw) >= (x + gap_x):
                        px = w - rw
                    else:
                        px = x
                    py = y + max(0, (row_h - rh) // 2)
                    item.place(x=px, y=py, width=rw, height=rh)
                    x = px + rw + gap_x
                y += row_h + (gap_y if row_idx < len(rows) - 1 else 0)
            self._preset_bar.configure(height=max(y, dp(24)))
        except tk.TclError:
            pass

    def refresh_theme(self) -> None:
        """深浅色主题热切换时原位刷新终端卡片、标题栏图标按钮、RX/TX 文本框、边框与高亮 Tag 颜色。"""
        self._card.configure(
            bg=THEME.bg_card,
            highlightbackground=THEME.border,
            highlightcolor=THEME.border,
        )
        self._rx_dot.configure(bg=THEME.bg_card)
        self._rx_dot.itemconfigure(self._rx_dot_id, fill=THEME.sky)
        self._title_vdiv.configure(bg=THEME.border_faint)
        self._div_rx_top.configure(bg=THEME.border_faint)
        self._div_rx_ctrl.configure(bg=THEME.border_faint)
        self._div_search.configure(bg=THEME.border_faint)
        self._div_tx_top.configure(bg=THEME.border_faint)
        self._search_placeholder.configure(bg=THEME.bg_input, fg=THEME.text_muted)
        for btn in self._panel_icon_btns:
            btn.refresh_theme()
        self._rx_wrap.configure(bg=THEME.border)
        self._rx_text.configure(
            bg=THEME.bg_input,
            fg=THEME.text_primary,
            insertbackground=THEME.accent,
            selectbackground=THEME.selection_bg,
            selectforeground=THEME.text_primary,
        )
        self._configure_rx_text_tags()
        if self._search_var.get():
            self._apply_current_search_tag(scroll=False)
        else:
            self._search_count_lbl.configure(foreground=THEME.text_muted)
        self._tx_border.configure(bg=THEME.accent if self._tx_focused else THEME.border)
        self._tx_input.configure(
            bg=THEME.bg_input,
            fg=THEME.text_primary,
            insertbackground=THEME.accent,
            selectbackground=THEME.selection_bg,
            selectforeground=THEME.text_primary,
        )
        if hasattr(self, "_esp_at_menu"):
            self._esp_at_menu.configure(
                bg=THEME.bg_card,
                fg=THEME.text_primary,
                activebackground=THEME.accent_soft,
                activeforeground=THEME.text_primary,
            )
        self._validate_tx_input()
        self._relayout_preset_bar(force=True)

    # ------------------------------------------------------------------
    # 采样率切换、方向过滤、关键字搜索、Vivado 风格窗控与无损状态迁移
    # ------------------------------------------------------------------
    def _normalize_dir_filter(self, mode: str) -> str:
        key = str(mode).strip()
        if key in self._dir_label_to_mode:
            return self._dir_label_to_mode[key]
        low = key.lower()
        if low in self._dir_mode_to_label:
            return low
        return "all"

    def get_direction_filter(self) -> str:
        """返回当前终端方向过滤模式 (`'all'` | `'rx'` | `'tx'`)。"""
        return self._dir_filter

    def set_direction_filter(self, mode: str) -> None:
        """设置终端显示方向过滤模式（支持 `'all'`/`'rx'`/`'tx'` 或 `'全部'`/`'仅RX'`/`'仅TX'`）并无损重绘。"""
        resolved = self._normalize_dir_filter(mode)
        changed = resolved != self._dir_filter
        self._dir_filter = resolved
        label = self._dir_mode_to_label[resolved]
        self._syncing_dir_filter = True
        try:
            if self._dir_filter_var.get() != label:
                self._dir_filter_var.set(label)
        finally:
            self._syncing_dir_filter = False
        if changed:
            self._rerender_all_records()

    def _on_dir_filter_selected(self, _event: tk.Event) -> None:
        if self._syncing_dir_filter:
            return
        resolved = self._normalize_dir_filter(self._dir_filter_var.get())
        self._dir_filter = resolved
        self._rerender_all_records()
        if self._on_dir_filter_change is not None:
            self._on_dir_filter_change(resolved)
        self._notify(f"终端方向过滤已切换为「{self._dir_mode_to_label[resolved]}」")

    # ---- 关键字搜索条 ----
    def _on_ctrl_f(self, _event: tk.Event) -> str:
        self.focus_search()
        return "break"

    def _sync_search_placeholder(self) -> None:
        try:
            if self._search_var.get() or self._search_entry_focused:
                self._search_placeholder.place_forget()
            else:
                self._search_placeholder.place(x=dp(6), rely=0.5, anchor="w")
        except tk.TclError:
            pass

    def _on_search_focus_in(self, _event: tk.Event) -> None:
        self._search_entry_focused = True
        self._sync_search_placeholder()

    def _on_search_focus_out(self, _event: tk.Event) -> None:
        self._search_entry_focused = False
        self._sync_search_placeholder()

    def _cancel_search_debounce(self) -> None:
        if self._search_debounce_after_id is not None:
            try:
                self.after_cancel(self._search_debounce_after_id)
            except Exception:
                pass
            self._search_debounce_after_id = None

    def _on_terminal_destroy(self, event: tk.Event) -> None:
        if event.widget is self:
            self._cancel_search_debounce()
            self.stop_timed_send()

    def _run_debounced_search(self) -> None:
        self._search_debounce_after_id = None
        try:
            if not self.winfo_exists():
                return
        except tk.TclError:
            return
        self._refresh_search_highlights(jump_to_first=True, allow_buffer_expand=True)

    def _on_search_enter(self, _event: tk.Event) -> str:
        if self._search_debounce_after_id is not None:
            self._cancel_search_debounce()
            self._refresh_search_highlights(jump_to_first=True, allow_buffer_expand=True)
            return "break"
        self.find_next_match()
        return "break"

    def _on_search_shift_enter(self, _event: tk.Event) -> str:
        if self._search_debounce_after_id is not None:
            self._cancel_search_debounce()
            self._refresh_search_highlights(jump_to_first=True, allow_buffer_expand=True)
            return "break"
        self.find_prev_match()
        return "break"

    def _on_search_escape(self, _event: tk.Event) -> str:
        self.clear_search()
        return "break"

    def _on_search_var_changed(self, *_args: object) -> None:
        self._sync_search_placeholder()
        if self._suppress_search_debounce:
            return
        self._cancel_search_debounce()
        try:
            if not self.winfo_exists():
                return
            self._search_debounce_after_id = self.after(
                self.SEARCH_DEBOUNCE_MS,
                self._run_debounced_search,
            )
        except tk.TclError:
            self._search_debounce_after_id = None

    def focus_search(self) -> None:
        """聚焦搜索输入框并选中现有关键字（供 Ctrl+F 调用）。"""
        try:
            self._search_entry.focus_set()
            self._search_entry.selection_range(0, tk.END)
            self._search_entry.icursor(tk.END)
        except tk.TclError:
            pass

    def get_search_query(self) -> str:
        """返回当前搜索框中的关键字文本。"""
        return self._search_var.get()

    def _get_active_search_query(self) -> str:
        """返回当前活动搜索关键字。"""
        return self._search_var.get()

    def _needs_search_buffer_expand(self) -> bool:
        """判断当前是否存在尚未展开到视图中的历史/5Hz抽样记录需要在显式搜索时从 _records 拉取。"""
        query = self._get_active_search_query()
        if not query:
            return False
        return query != self._last_rendered_search_query or (
            self._last_full_render_seq != self._event_seq
            and (
                self._has_unrendered_records
                or self._pending_rx_display_entry is not None
                or self._rx_display_interval_s > 0.0
            )
        )

    def set_search_query(self, query: str) -> int:
        """编程式设置搜索关键字并立即高亮匹配项，返回命中条数。"""
        q = str(query)
        self._cancel_search_debounce()
        if self._search_var.get() != q:
            self._suppress_search_debounce = True
            try:
                self._search_var.set(q)
            finally:
                self._suppress_search_debounce = False
        self._refresh_search_highlights(jump_to_first=True, allow_buffer_expand=True)
        return len(self._search_matches)

    def clear_search(self) -> None:
        """清空搜索关键字与全部高亮标记。"""
        self._cancel_search_debounce()
        if self._search_var.get():
            self._suppress_search_debounce = True
            try:
                self._search_var.set("")
            finally:
                self._suppress_search_debounce = False
            self._refresh_search_highlights(jump_to_first=False, allow_buffer_expand=True)
        else:
            if self._last_rendered_search_query:
                self._rerender_all_records(from_search=True)
            self._refresh_search_highlights(jump_to_first=False, allow_buffer_expand=False)
        self._sync_search_placeholder()

    @property
    def search_match_count(self) -> int:
        """当前终端视图中搜索命中的总数。"""
        return len(self._search_matches)

    def find_next_match(self) -> int:
        """跳转到下一处搜索匹配项并滚动可见，返回当前 1-based 匹配序号（无匹配返回 0）。"""
        if not self._search_var.get():
            return 0
        if self._search_debounce_after_id is not None:
            self._cancel_search_debounce()
            self._refresh_search_highlights(jump_to_first=True, allow_buffer_expand=True)
            return (self._search_current_idx + 1) if self._search_matches else 0
        if not self._search_matches:
            self._refresh_search_highlights(jump_to_first=True, allow_buffer_expand=True)
            return (self._search_current_idx + 1) if self._search_matches else 0
        if self._needs_search_buffer_expand():
            self._refresh_search_highlights(jump_to_first=False, allow_buffer_expand=True)
            if not self._search_matches:
                return 0
        self._search_current_idx = (self._search_current_idx + 1) % len(self._search_matches)
        self._apply_current_search_tag(scroll=True)
        return self._search_current_idx + 1

    def find_prev_match(self) -> int:
        """跳转到上一处搜索匹配项并滚动可见，返回当前 1-based 匹配序号（无匹配返回 0）。"""
        if not self._search_var.get():
            return 0
        if self._search_debounce_after_id is not None:
            self._cancel_search_debounce()
            self._refresh_search_highlights(jump_to_first=True, allow_buffer_expand=True)
            return (self._search_current_idx + 1) if self._search_matches else 0
        if not self._search_matches:
            self._refresh_search_highlights(jump_to_first=True, allow_buffer_expand=True)
            return (self._search_current_idx + 1) if self._search_matches else 0
        if self._needs_search_buffer_expand():
            self._refresh_search_highlights(jump_to_first=False, allow_buffer_expand=True)
            if not self._search_matches:
                return 0
        self._search_current_idx = (self._search_current_idx - 1) % len(self._search_matches)
        self._apply_current_search_tag(scroll=True)
        return self._search_current_idx + 1

    def _update_search_count_label(self) -> None:
        total = len(self._search_matches)
        if total == 0 or not (0 <= self._search_current_idx < total):
            self._search_count_lbl.configure(
                text="0/0",
                foreground=THEME.danger if self._search_var.get() else THEME.text_muted,
            )
            return
        suffix = "+" if self._search_truncated else ""
        self._search_count_lbl.configure(
            text=f"{self._search_current_idx + 1}/{total}{suffix}",
            foreground=THEME.accent,
        )

    def _append_search_highlights_from(self, scan_start: str) -> None:
        """实时流增量追加路径：仅扫描新插入文本区间 [scan_start, tk.END)，零全量重渲染、零滚动跳变。"""
        query = self._get_active_search_query()
        if not query:
            return

        line_start = self._rx_text.index(f"{scan_start} linestart")
        while self._search_matches and self._rx_text.compare(
            self._search_matches[-1][0], ">=", line_start
        ):
            self._search_matches.pop()
        self._rx_text.tag_remove("search_hit", line_start, tk.END)

        if len(self._search_matches) >= self.MAX_SEARCH_MATCHES:
            if not self._search_truncated:
                extra = self._rx_text.search(query, line_start, stopindex=tk.END, nocase=True)
                if extra:
                    self._search_truncated = True
                    self._update_search_count_label()
            return

        start_pos = line_start
        count_var = tk.IntVar(master=self, value=0)
        added = 0
        while len(self._search_matches) < self.MAX_SEARCH_MATCHES:
            idx = self._rx_text.search(
                query,
                start_pos,
                stopindex=tk.END,
                nocase=True,
                count=count_var,
            )
            if not idx:
                break
            match_len = count_var.get()
            if match_len <= 0:
                break
            end_idx = f"{idx}+{match_len}c"
            self._search_matches.append((idx, end_idx))
            self._rx_text.tag_add("search_hit", idx, end_idx)
            start_pos = end_idx
            added += 1
        else:
            extra = self._rx_text.search(query, start_pos, stopindex=tk.END, nocase=True)
            if extra:
                self._search_truncated = True

        if added == 0 and not self._search_truncated:
            return

        total = len(self._search_matches)
        if total == 0:
            self._search_current_idx = -1
            self._search_count_lbl.configure(text="0/0", foreground=THEME.danger)
            return

        if self._search_current_idx < 0 or self._search_current_idx >= total:
            self._search_current_idx = 0
            self._apply_current_search_tag(scroll=False)
        else:
            self._update_search_count_label()

    def _refresh_search_highlights(
        self,
        *,
        jump_to_first: bool = False,
        allow_buffer_expand: bool = True,
    ) -> int:
        query = self._get_active_search_query()
        saved_y: Optional[float] = None
        if not jump_to_first:
            try:
                saved_y = float(self._rx_text.yview()[0])
            except Exception:
                saved_y = None

        did_rerender = False
        if allow_buffer_expand and not self._in_rerender:
            if query:
                if self._needs_search_buffer_expand():
                    self._rerender_all_records(from_search=True)
                    did_rerender = True
            elif self._last_rendered_search_query:
                self._rerender_all_records(from_search=True)
                did_rerender = True
                if not self._pause_scroll_var.get():
                    self._rx_text.see(tk.END)

        self._rx_text.tag_remove("search_hit", "1.0", tk.END)
        self._rx_text.tag_remove("search_cur", "1.0", tk.END)
        self._search_matches.clear()
        self._search_truncated = False

        if not query:
            self._search_current_idx = -1
            self._search_count_lbl.configure(text="0/0", foreground=THEME.text_muted)
            return 0

        start_pos = "1.0"
        count_var = tk.IntVar(master=self, value=0)
        while len(self._search_matches) < self.MAX_SEARCH_MATCHES:
            idx = self._rx_text.search(
                query,
                start_pos,
                stopindex=tk.END,
                nocase=True,
                count=count_var,
            )
            if not idx:
                break
            match_len = count_var.get()
            if match_len <= 0:
                break
            end_idx = f"{idx}+{match_len}c"
            self._search_matches.append((idx, end_idx))
            self._rx_text.tag_add("search_hit", idx, end_idx)
            start_pos = end_idx
        else:
            extra = self._rx_text.search(query, start_pos, stopindex=tk.END, nocase=True)
            if extra:
                self._search_truncated = True

        total = len(self._search_matches)
        if total == 0:
            self._search_current_idx = -1
            self._search_count_lbl.configure(text="0/0", foreground=THEME.danger)
            if not jump_to_first and did_rerender and saved_y is not None:
                try:
                    self._rx_text.yview_moveto(saved_y)
                except tk.TclError:
                    pass
            return 0

        if jump_to_first or self._search_current_idx < 0 or self._search_current_idx >= total:
            self._search_current_idx = 0
        self._apply_current_search_tag(scroll=jump_to_first)
        if not jump_to_first and did_rerender and saved_y is not None:
            try:
                self._rx_text.yview_moveto(saved_y)
            except tk.TclError:
                pass
        return total

    def _apply_current_search_tag(self, *, scroll: bool = True) -> None:
        self._rx_text.tag_remove("search_cur", "1.0", tk.END)
        total = len(self._search_matches)
        if total == 0 or not (0 <= self._search_current_idx < total):
            self._update_search_count_label()
            return
        cur_start, cur_end = self._search_matches[self._search_current_idx]
        self._rx_text.tag_add("search_cur", cur_start, cur_end)
        if scroll:
            self._rx_text.see(cur_start)
        self._update_search_count_label()

    # ---- RX 显示限频（仅限屏幕刷新，内部 _records 100% 无损） ----
    def get_rx_display_hz(self) -> Optional[float]:
        """返回当前 RX 屏幕显示限频频率 (Hz)，None 表示全速不限频。"""
        return self._rx_display_hz

    def set_rx_display_hz(self, hz: Optional[float]) -> None:
        """设置 RX 屏幕显示限频（例如 5.0 Hz；传 None/<=0 切换为全速并无损展开历史缓冲）。"""
        prev_hz = self._rx_display_hz
        if hz is None or float(hz) <= 0.0:
            self._rx_display_hz = None
            self._rx_display_interval_s = 0.0
            if prev_hz is not None:
                if self._pause_scroll_var.get():
                    self._pending_rx_display_entry = None
                    self._paused_dirty = True
                else:
                    self._rerender_all_records()
        else:
            self._rx_display_hz = float(hz)
            self._rx_display_interval_s = 1.0 / self._rx_display_hz

    def _on_rx_rate_selected(self, _event: tk.Event) -> None:
        if self._syncing_rx_rate:
            return
        is_5hz = self._rx_rate_var.get().strip() == self.RX_RATE_LABEL_5HZ
        self._rx_rate_5hz = is_5hz
        self.set_rx_display_hz(5.0 if is_5hz else None)
        if self._on_rx_rate_mode_change is not None:
            self._on_rx_rate_mode_change(is_5hz)
        else:
            mode_zh = "5 Hz（1秒5次，后台100%无损存储）" if is_5hz else "全速"
            self._notify(f"终端显示采样模式已切换为 {mode_zh}")

    def get_rx_sample_5hz(self) -> bool:
        """返回终端是否启用 5 Hz（1秒5次）RX 采样显示模式。"""
        return self._rx_rate_5hz

    def set_rx_sample_5hz(self, enabled: bool) -> None:
        """同步终端采样率下拉框状态并更新显示限频（True=5 Hz，False=全速）。"""
        self._rx_rate_5hz = bool(enabled)
        target_label = self.RX_RATE_LABEL_5HZ if self._rx_rate_5hz else self.RX_RATE_LABEL_FULL
        self._syncing_rx_rate = True
        try:
            if self._rx_rate_var.get() != target_label:
                self._rx_rate_var.set(target_label)
        finally:
            self._syncing_rx_rate = False
        self.set_rx_display_hz(5.0 if self._rx_rate_5hz else None)

    def _handle_collapse_click(self) -> None:
        if self._on_collapse_toggle is not None:
            self._on_collapse_toggle()
        else:
            self.set_panel_window_state(
                collapsed=not self._collapsed,
                maximized=False,
                floating=self._floating,
            )

    def _handle_maximize_click(self) -> None:
        if self._on_maximize_toggle is not None:
            self._on_maximize_toggle()

    def _handle_float_click(self) -> None:
        if self._on_float_toggle is not None:
            self._on_float_toggle()

    def hide_tooltips(self) -> None:
        """立即隐藏标题栏按钮悬浮提示框（供浮出/停靠/关闭清理调用）。"""
        for btn in self._panel_icon_btns:
            btn.hide_tooltip()

    @property
    def is_collapsed(self) -> bool:
        return self._collapsed

    def get_header_height(self) -> int:
        """返回折叠态标题栏所需的最小高度（物理像素）。"""
        try:
            self._title_bar.update_idletasks()
            return max(dp(32), int(self._title_bar.winfo_reqheight()) + 4)
        except Exception:
            return dp(36)

    def set_panel_window_state(
        self,
        *,
        collapsed: bool = False,
        maximized: bool = False,
        floating: bool = False,
    ) -> None:
        """更新 Vivado 风格 3 态窗控按钮外观、提示文案以及折叠/展开可见性。"""
        self._collapsed = bool(collapsed) and not bool(floating)
        self._maximized = bool(maximized) and not self._collapsed
        self._floating = bool(floating)

        body_widgets = (
            self._div_rx_top,
            self._rx_ctrl_bar,
            self._div_rx_ctrl,
            self._search_bar,
            self._div_search,
            self._rx_wrap,
            self._div_tx_top,
            self._tx_card,
        )
        if self._collapsed:
            self._card.grid_rowconfigure(6, weight=0)
            for w in body_widgets:
                w.grid_remove()
        else:
            self._card.grid_rowconfigure(6, weight=1)
            for w in body_widgets:
                w.grid()
            self._relayout_preset_bar(force=True)

        if self._floating:
            self._btn_collapse.set_icon("collapse", "最小化独立窗口", active=False)
            if self._maximized:
                self._btn_maximize.set_icon("restore", "还原独立窗口", active=True)
            else:
                self._btn_maximize.set_icon("maximize", "最大化独立窗口", active=False)
            self._btn_float.set_icon("dock", "停靠回主窗口", active=True)
        else:
            if self._collapsed:
                self._btn_collapse.set_icon("expand", "展开终端面板", active=True)
            else:
                self._btn_collapse.set_icon("collapse", "收起终端面板", active=False)
            if self._maximized:
                self._btn_maximize.set_icon("restore", "还原分屏布局", active=True)
            else:
                self._btn_maximize.set_icon("maximize", "最大化展开终端", active=False)
            self._btn_float.set_icon("float", "浮出为独立窗口", active=False)

    def export_custom_presets(self) -> List[Dict[str, Any]]:
        """导出自定义快捷预设列表为纯 JSON 字典列表（供会话持久化使用）。"""
        return [
            {
                "label": p.label,
                "payload": p.payload,
                "hex_mode": bool(p.hex_mode),
                "append_crlf": bool(p.append_crlf),
            }
            for p in self._custom_presets
        ]

    def import_custom_presets(self, presets: Sequence[Any]) -> None:
        """从字典或 QuickPreset 序列恢复自定义快捷预设并同步按钮标签。"""
        parsed: List[QuickPreset] = []
        for idx, item in enumerate(presets):
            if isinstance(item, QuickPreset):
                parsed.append(
                    QuickPreset(
                        label=str(item.label).strip()[:32] or f"自定义{idx + 1}",
                        payload=str(item.payload),
                        hex_mode=bool(item.hex_mode),
                        append_crlf=bool(item.append_crlf),
                    )
                )
            elif isinstance(item, dict):
                raw_label = item.get("label")
                label = (
                    raw_label.strip()[:32]
                    if isinstance(raw_label, str) and raw_label.strip()
                    else f"自定义{idx + 1}"
                )
                raw_payload = item.get("payload")
                payload = raw_payload if isinstance(raw_payload, str) else ""
                parsed.append(
                    QuickPreset(
                        label=label,
                        payload=payload,
                        hex_mode=bool(item.get("hex_mode", False)),
                        append_crlf=bool(item.get("append_crlf", False)),
                    )
                )
        if not parsed:
            return
        slot_count = max(len(self._custom_btns), 2)
        while len(parsed) < slot_count:
            fallback_idx = len(parsed)
            if fallback_idx < len(self._custom_presets):
                fb = self._custom_presets[fallback_idx]
                parsed.append(QuickPreset(fb.label, fb.payload, fb.hex_mode, fb.append_crlf))
            else:
                parsed.append(QuickPreset(f"自定义{fallback_idx + 1}", "", hex_mode=False, append_crlf=True))
        self._custom_presets = parsed
        for idx, btn in enumerate(self._custom_btns):
            if idx < len(self._custom_presets):
                btn.configure(text=self._custom_presets[idx].label)
        self._relayout_preset_bar(force=True)

    def export_state(self) -> Dict[str, Any]:
        """无损导出终端全部日志记录、系统消息、解码/显示/过滤/搜索选项、预设与发送框文本（供浮出/停靠切换使用）。"""
        return {
            "records": list(self._records),
            "record_seqs": list(self._record_seqs),
            "total_record_bytes": self._total_record_bytes,
            "sys_entries": list(self._sys_entries),
            "event_seq": self._event_seq,
            "paused_dirty": self._paused_dirty,
            "encoding": self._encoding,
            "rx_mode": self._rx_mode_var.get(),
            "rx_rate_5hz": self._rx_rate_5hz,
            "rx_display_hz": self._rx_display_hz,
            "dir_filter": self._dir_filter,
            "search_query": self.get_search_query(),
            "show_ts": bool(self._show_ts_var.get()),
            "show_tx": self._dir_filter in ("all", "tx"),
            "pause_scroll": bool(self._pause_scroll_var.get()),
            "tx_mode": self._tx_mode_var.get(),
            "crlf": bool(self._crlf_var.get()),
            "timer_ms": self._timer_ms_var.get(),
            "tx_text": self._get_tx_raw_text(),
            "presets": [
                QuickPreset(p.label, p.payload, p.hex_mode, p.append_crlf)
                for p in self._presets
            ],
            "custom_presets": self.export_custom_presets(),
            "custom_slot_cursor": self._custom_slot_cursor,
            "connected": self._connected,
        }

    def import_state(self, state: Dict[str, Any]) -> None:
        """从 `export_state()` 快照 100% 无损恢复终端日志、系统消息与全部控件状态。"""
        self._records = deque(state.get("records", ()))
        saved_seqs = state.get("record_seqs")
        if saved_seqs is not None and len(saved_seqs) == len(self._records):
            self._record_seqs = deque(int(s) for s in saved_seqs)
        else:
            self._record_seqs = deque(range(1, len(self._records) + 1))

        self._total_record_bytes = int(
            state.get("total_record_bytes", sum(len(r.raw_bytes) for r in self._records))
        )

        raw_sys = state.get("sys_entries")
        if raw_sys is not None:
            self._sys_entries = deque(raw_sys, maxlen=self.MAX_DISPLAY_ENTRIES)
        else:
            # 兼容旧版 display_entries 格式
            self._sys_entries = deque(maxlen=self.MAX_DISPLAY_ENTRIES)
            next_seq = (self._record_seqs[-1] if self._record_seqs else 0) + 1
            for item in state.get("display_entries", ()):
                if isinstance(item, tuple) and len(item) >= 4 and item[0] == "sys":
                    self._sys_entries.append((next_seq, float(item[1]), str(item[2]), str(item[3])))
                    next_seq += 1

        max_rec_seq = self._record_seqs[-1] if self._record_seqs else 0
        max_sys_seq = self._sys_entries[-1][0] if self._sys_entries else 0
        self._event_seq = max(int(state.get("event_seq", 0)), max_rec_seq, max_sys_seq)
        self._pending_rx_display_entry = None
        self._last_rx_display_t = 0.0
        self._paused_dirty = bool(state.get("paused_dirty", False))

        enc = state.get("encoding", TextEncoding.UTF8)
        if not isinstance(enc, TextEncoding):
            enc = TextEncoding.UTF8
        self._encoding = enc
        self._enc_var.set(enc.value.upper())

        self._rx_mode_var.set(str(state.get("rx_mode", "text")))
        self._rx_rate_5hz = bool(state.get("rx_rate_5hz", True))
        target_label = self.RX_RATE_LABEL_5HZ if self._rx_rate_5hz else self.RX_RATE_LABEL_FULL
        self._syncing_rx_rate = True
        try:
            self._rx_rate_var.set(target_label)
        finally:
            self._syncing_rx_rate = False
        if "rx_display_hz" in state:
            raw_hz = state["rx_display_hz"]
            self._rx_display_hz = float(raw_hz) if (raw_hz is not None and float(raw_hz) > 0.0) else None
        else:
            self._rx_display_hz = 5.0 if self._rx_rate_5hz else None
        self._rx_display_interval_s = (1.0 / self._rx_display_hz) if self._rx_display_hz else 0.0

        self._show_ts_var.set(bool(state.get("show_ts", True)))
        if "dir_filter" in state:
            dir_mode = self._normalize_dir_filter(str(state["dir_filter"]))
        else:
            dir_mode = "all" if bool(state.get("show_tx", True)) else "rx"
        self._dir_filter = dir_mode
        self._syncing_dir_filter = True
        try:
            self._dir_filter_var.set(self._dir_mode_to_label[dir_mode])
        finally:
            self._syncing_dir_filter = False

        self._tx_mode_var.set(str(state.get("tx_mode", "text")))
        self._crlf_var.set(bool(state.get("crlf", True)))
        self._on_tx_mode_change()
        self._timer_ms_var.set(str(state.get("timer_ms", "1000")))

        self._tx_input.delete("1.0", tk.END)
        tx_text = str(state.get("tx_text", ""))
        if tx_text:
            self._tx_input.insert("1.0", tx_text)

        if "presets" in state and state["presets"]:
            self._presets = [
                QuickPreset(p.label, p.payload, p.hex_mode, p.append_crlf)
                for p in state["presets"]
            ]
        if "custom_presets" in state and state["custom_presets"]:
            self.import_custom_presets(state["custom_presets"])
        self._custom_slot_cursor = int(state.get("custom_slot_cursor", 0))
        self._connected = bool(state.get("connected", False))

        self._rec_count_lbl.configure(text=f"{len(self._records)} 条")
        pause_scroll = bool(state.get("pause_scroll", False))
        self._paused_dirty = False
        self._pause_scroll_var.set(pause_scroll)
        self._rerender_all_records()

        search_q = str(state.get("search_query", ""))
        if search_q != self._search_var.get():
            self.set_search_query(search_q)
        elif search_q:
            self._refresh_search_highlights(jump_to_first=True)
        self._sync_search_placeholder()

        self._paused_dirty = bool(state.get("paused_dirty", False)) if pause_scroll else False
        self._validate_tx_input()

    # ------------------------------------------------------------------
    # 公开接口（供 MainWindow 调用）
    # ------------------------------------------------------------------
    @classmethod
    def _is_routine_sensor_line(cls, line: str) -> bool:
        """判断单行解码文本是否为高频连续传感器数据行（5 Hz 模式下合并刷新，交互帧立即直出）。"""
        if line.startswith(cls._SENSOR_FRAME_PREFIX):
            return True
        if line.startswith(cls._INTERACTIVE_RX_PREFIXES):
            return False
        if line.endswith("\n") and "," in line and parse_csv_line(line) is not None:
            return True
        return False

    def flush_pending_display(self, *, force: bool = True) -> bool:
        """刷新 5 Hz 采样显示槽位中挂起的最新一条 RX 记录（防止尾部帧在断开/切换时丢失）。"""
        pending = self._pending_rx_display_entry
        if pending is None:
            return False

        if self._pause_scroll_var.get():
            if force:
                self._pending_rx_display_entry = None
                self._paused_dirty = True
            return False

        now = time.perf_counter()
        if (
            not force
            and self._rx_display_interval_s > 0.0
            and (now - self._last_rx_display_t) < self._rx_display_interval_s
        ):
            return False

        self._pending_rx_display_entry = None
        self._last_rx_display_t = now

        rec, text_line, _is_hex_entry = pending
        if self._dir_filter not in ("all", "rx"):
            return False

        cur_hex = self._rx_mode_var.get() == "hex"
        show_ts = bool(self._show_ts_var.get())
        out_segments: List[object] = []

        if cur_hex:
            self._emit_hex_record(rec, show_ts=show_ts, out_segments=out_segments)
        elif text_line:
            self._emit_sanitized_rx_text(
                rec.timestamp_s,
                text_line,
                show_ts=show_ts,
                out_segments=out_segments,
            )

        if not out_segments:
            return False

        insert_start = self._rx_text.index("end-1c")
        trimmed_lines = 0
        self._rx_text.configure(state="normal")
        try:
            self._rx_text.insert(tk.END, *out_segments)
            trimmed_lines = self._trim_text_lines_if_needed()
        finally:
            self._rx_text.configure(state="disabled")

        if self._get_active_search_query():
            if trimmed_lines > 0:
                self._refresh_search_highlights(
                    jump_to_first=False,
                    allow_buffer_expand=False,
                )
            else:
                self._append_search_highlights_from(insert_start)
        else:
            self._rx_text.see(tk.END)
        return True

    def append_record(self, record: LogRecord) -> None:
        """追加单条 RX/TX 原始记录。"""
        self.append_records((record,))

    def append_records(self, records: Sequence[LogRecord]) -> None:
        """批量追加多条 RX/TX 原始记录：100% 无损写入 _records，显示层按需执行 5 Hz 采样渲染。"""
        if not records:
            return

        for rec in records:
            self._event_seq += 1
            self._records.append(rec)
            self._record_seqs.append(self._event_seq)
            self._total_record_bytes += len(rec.raw_bytes)
            while self._records and (
                len(self._records) > self.MAX_RECORDS
                or (self._total_record_bytes > self.MAX_RECORD_BYTES and len(self._records) > 1)
            ):
                old = self._records.popleft()
                self._record_seqs.popleft()
                self._total_record_bytes = max(0, self._total_record_bytes - len(old.raw_bytes))

        self._rec_count_lbl.configure(text=f"{len(self._records)} 条")

        # 暂停滚屏期间：仅累积无损 _records 与计数器，绝不触碰 tk.Text 以冻结当前视口
        if self._pause_scroll_var.get():
            self._paused_dirty = True
            return

        if self._paused_dirty:
            self._paused_dirty = False
            self._rerender_all_records()
            return

        hex_mode = self._rx_mode_var.get() == "hex"
        show_ts = bool(self._show_ts_var.get())
        show_rx = self._dir_filter in ("all", "rx")
        show_tx = self._dir_filter in ("all", "tx")
        throttled = self._rx_display_interval_s > 0.0

        # 全速模式下若单次批量追加预估行数已达到显示窗口上限，直接走 O(Window) 尾部重渲染
        if not throttled:
            batch_est_lines = 0
            for rec in records:
                batch_est_lines += self._estimate_record_lines(
                    rec, hex_mode=hex_mode, show_rx=show_rx, show_tx=show_tx
                )
                if batch_est_lines >= self.MAX_TEXT_LINES:
                    self._rerender_all_records()
                    return

        now = time.perf_counter()
        out_segments: List[object] = []
        wrote_any = False
        trimmed_lines = 0
        insert_start = self._rx_text.index("end-1c")
        self._rx_text.configure(state="normal")
        try:
            for rec in records:
                if rec.direction == "TX":
                    if show_tx:
                        self._insert_formatted_record(
                            rec,
                            hex_mode=hex_mode,
                            show_ts=show_ts,
                            rx_decoder=self._rx_decoder,
                            out_segments=out_segments,
                        )
                else:
                    # 始终按严格顺序喂入 _rx_decoder，确保跨包二进制帧与 UTF-8/GBK 汉字永不失步
                    decoded_raw = self._rx_decoder.feed(rec.raw_bytes)
                    if not show_rx:
                        continue

                    if not throttled:
                        if hex_mode:
                            self._emit_hex_record(rec, show_ts=show_ts, out_segments=out_segments)
                        elif decoded_raw:
                            self._emit_sanitized_rx_text(
                                rec.timestamp_s,
                                decoded_raw,
                                show_ts=show_ts,
                                out_segments=out_segments,
                            )
                    else:
                        self._process_throttled_rx_record(
                            rec,
                            decoded_raw=decoded_raw,
                            hex_mode=hex_mode,
                            show_ts=show_ts,
                            now=now,
                            out_segments=out_segments,
                        )

                if len(out_segments) >= 4000:
                    self._rx_text.insert(tk.END, *out_segments)
                    out_segments.clear()
                    wrote_any = True

            if out_segments:
                self._rx_text.insert(tk.END, *out_segments)
                out_segments.clear()
                wrote_any = True
            if wrote_any:
                trimmed_lines = self._trim_text_lines_if_needed()
        finally:
            self._rx_text.configure(state="disabled")

        if not throttled and not self._has_unrendered_records and self._pending_rx_display_entry is None:
            self._last_full_render_seq = self._event_seq

        if wrote_any:
            if self._get_active_search_query():
                if trimmed_lines > 0:
                    self._refresh_search_highlights(
                        jump_to_first=False,
                        allow_buffer_expand=False,
                    )
                else:
                    self._append_search_highlights_from(insert_start)
            else:
                self._rx_text.see(tk.END)

    def _process_throttled_rx_record(
        self,
        rec: LogRecord,
        *,
        decoded_raw: str,
        hex_mode: bool,
        show_ts: bool,
        now: float,
        out_segments: List[object],
    ) -> None:
        if hex_mode:
            has_interactive = False
            if decoded_raw:
                for ln in decoded_raw.splitlines(keepends=True):
                    plain_ln = strip_ansi_text(ln)
                    if plain_ln and not self._is_routine_sensor_line(plain_ln):
                        has_interactive = True
                        break
            if has_interactive:
                self._emit_hex_record(rec, show_ts=show_ts, out_segments=out_segments)
            else:
                if self._pending_rx_display_entry is not None:
                    self._has_unrendered_records = True
                self._pending_rx_display_entry = (rec, None, True)
                if (now - self._last_rx_display_t) >= self._rx_display_interval_s:
                    self._emit_hex_record(rec, show_ts=show_ts, out_segments=out_segments)
                    self._pending_rx_display_entry = None
                    self._last_rx_display_t = now
                else:
                    self._has_unrendered_records = True
            return

        if not decoded_raw:
            return

        immediate_parts: List[str] = []
        latest_sensor_line: Optional[str] = None
        sensor_line_count = 0
        for ln in decoded_raw.splitlines(keepends=True):
            plain_ln = strip_ansi_text(ln)
            if self._is_routine_sensor_line(plain_ln):
                latest_sensor_line = ln
                sensor_line_count += 1
            else:
                immediate_parts.append(ln)

        if sensor_line_count > 1:
            self._has_unrendered_records = True

        if immediate_parts:
            self._emit_sanitized_rx_text(
                rec.timestamp_s,
                "".join(immediate_parts),
                show_ts=show_ts,
                out_segments=out_segments,
            )

        if latest_sensor_line is not None:
            if self._pending_rx_display_entry is not None:
                self._has_unrendered_records = True
            self._pending_rx_display_entry = (rec, latest_sensor_line, False)
            if (now - self._last_rx_display_t) >= self._rx_display_interval_s:
                self._emit_sanitized_rx_text(
                    rec.timestamp_s,
                    latest_sensor_line,
                    show_ts=show_ts,
                    out_segments=out_segments,
                )
                self._pending_rx_display_entry = None
                self._last_rx_display_t = now
            else:
                self._has_unrendered_records = True

    def append_system_message(
        self,
        message: str,
        level: str = "info",
        *,
        timestamp_s: Optional[float] = None,
    ) -> None:
        """在终端中插入带时间戳的系统事件提示（记入独立时序队列，重渲染不消失，且不污染 raw_bytes 导出队列）。"""
        ts_s = time.time() if timestamp_s is None else float(timestamp_s)
        self._event_seq += 1
        self._sys_entries.append((self._event_seq, ts_s, message, level))

        if self._pause_scroll_var.get():
            self._paused_dirty = True
            return

        if self._paused_dirty:
            self._paused_dirty = False
            self._rerender_all_records()
            return

        show_ts = bool(self._show_ts_var.get())
        out_segments: List[object] = []
        insert_start = self._rx_text.index("end-1c")
        trimmed_lines = 0
        wrote_sys = False
        self._rx_text.configure(state="normal")
        try:
            self._insert_system_entry(
                ts_s,
                message,
                level,
                show_ts=show_ts,
                out_segments=out_segments,
            )
            if out_segments:
                self._rx_text.insert(tk.END, *out_segments)
                wrote_sys = True
                trimmed_lines = self._trim_text_lines_if_needed()
        finally:
            self._rx_text.configure(state="disabled")
        if wrote_sys:
            if self._get_active_search_query():
                if trimmed_lines > 0:
                    self._refresh_search_highlights(
                        jump_to_first=False,
                        allow_buffer_expand=False,
                    )
                else:
                    self._append_search_highlights_from(insert_start)
            else:
                self._rx_text.see(tk.END)

    def _on_pause_scroll_toggled(self) -> None:
        """切换「暂停滚屏」复选框回调：恢复滚屏时同步渲染暂停期积压的数据并定位至末尾。"""
        if not self._pause_scroll_var.get():
            if self._paused_dirty:
                self._paused_dirty = False
                self._rerender_all_records()
            else:
                self.flush_pending_display(force=True)
            if not self._search_var.get():
                self._rx_text.see(tk.END)

    def clear_rx(self) -> None:
        """清空接收显示区与内部日志缓存并重置增量解码器。"""
        self._records.clear()
        self._record_seqs.clear()
        self._total_record_bytes = 0
        self._sys_entries.clear()
        self._event_seq = 0
        self._pending_rx_display_entry = None
        self._last_rx_display_t = 0.0
        self._paused_dirty = False
        self._last_rendered_search_query = ""
        self._last_full_render_seq = 0
        self._has_unrendered_records = False
        self._rx_decoder.reset()
        self._rx_ansi_tag = "rx_body"
        self._rx_inferred_line_tag = None
        self._rx_line_open = False
        self._rx_line_len = 0
        self._rx_text.configure(state="normal")
        try:
            self._rx_text.delete("1.0", tk.END)
        finally:
            self._rx_text.configure(state="disabled")
        self._rec_count_lbl.configure(text="0 条")
        self._refresh_search_highlights(jump_to_first=False, allow_buffer_expand=False)
        self._notify("已清空收发终端日志")

    def set_connected(self, connected: bool) -> None:
        """同步串口连接状态；断开时自动安全停止定时发送。"""
        self._connected = bool(connected)
        if not self._connected:
            self.stop_timed_send()

    def stop_timed_send(self) -> None:
        """停止周期定时发送定时器（幂等安全，供断开串口与窗口关闭时调用）。"""
        self._timer_backoff_active = False
        if self._timer_after_id is not None:
            try:
                self.after_cancel(self._timer_after_id)
            except Exception:
                pass
            self._timer_after_id = None
        if self._timer_var.get():
            self._timer_var.set(False)

    def get_encoding(self) -> TextEncoding:
        """返回当前选择的文本编码枚举 (UTF-8 / GBK)。"""
        return self._encoding

    def set_encoding(self, encoding: TextEncoding, *, notify: bool = False) -> None:
        """编程式切换终端文本编码并基于原始 raw_bytes 无损重绘。"""
        enc = encoding if isinstance(encoding, TextEncoding) else TextEncoding.UTF8
        changed = enc != self._encoding
        self._encoding = enc
        label = enc.value.upper()
        if self._enc_var.get() != label:
            self._enc_var.set(label)
        if changed:
            self._rerender_all_records()
            self._validate_tx_input()
        if notify:
            if self._on_encoding_change is not None:
                self._on_encoding_change(enc)
            self._notify(f"已切换终端编码为 {label}（基于原始字节无损重译）")

    def get_records(self) -> List[LogRecord]:
        """返回原始日志记录列表副本（每条均含未篡改 raw_bytes）。"""
        return list(self._records)

    # ------------------------------------------------------------------
    # 无损重渲染与格式化实现（核心防坑 3、4、5）
    # ------------------------------------------------------------------
    def _emit_segment(
        self,
        text: str,
        tag: str,
        out_segments: Optional[List[object]] = None,
    ) -> None:
        if out_segments is not None:
            out_segments.append(text)
            out_segments.append((tag,))
        else:
            self._rx_text.insert(tk.END, text, (tag,))

    def _emit_plain(
        self,
        text: str,
        out_segments: Optional[List[object]] = None,
    ) -> None:
        if out_segments is not None:
            out_segments.append(text)
            out_segments.append(())
        else:
            self._rx_text.insert(tk.END, text)

    def _break_open_rx_line(
        self,
        out_segments: Optional[List[object]] = None,
    ) -> None:
        """在插入系统消息、HEX 或 TX 记录打断未换行 RX 行时，安全收尾并复位 ANSI/推断颜色状态。"""
        if self._rx_line_open:
            self._emit_plain("\n", out_segments)
            self._rx_line_open = False
            self._rx_line_len = 0
            self._rx_inferred_line_tag = None
            self._rx_ansi_tag = "rx_body"

    def _insert_system_entry(
        self,
        ts_s: float,
        message: str,
        level: str,
        *,
        show_ts: bool,
        out_segments: Optional[List[object]] = None,
    ) -> None:
        tag = {"info": "sys_info", "warn": "sys_warn", "error": "sys_err"}.get(level, "sys_info")
        self._break_open_rx_line(out_segments)
        if show_ts:
            ts = format_timestamp_ms(ts_s)
            self._emit_segment(f"[{ts}] ", "ts", out_segments)
        safe_msg = _sanitize_display_text(message).replace("\ufffd", "?").replace("\n", " ")
        self._emit_segment(f"[SYS] {safe_msg}\n", tag, out_segments)

    def _estimate_record_lines(
        self,
        rec: LogRecord,
        *,
        hex_mode: bool,
        show_rx: bool = True,
        show_tx: bool = True,
    ) -> int:
        if rec.direction == "TX":
            if not show_tx:
                return 0
        elif not show_rx:
            return 0
        raw = rec.raw_bytes
        raw_len = len(raw)
        if hex_mode:
            return max(1, (raw_len + self.HEX_BYTES_PER_LINE - 1) // self.HEX_BYTES_PER_LINE)
        nl_count = max(raw.count(b"\n"), raw.count(b"\r"))
        return max(1, nl_count + (raw_len // self.MAX_RX_LINE_CHARS))

    def _emit_hex_record(
        self,
        rec: LogRecord,
        *,
        show_ts: bool,
        out_segments: Optional[List[object]] = None,
    ) -> None:
        is_tx = rec.direction == "TX"
        ts_prefix = f"[{format_timestamp_ms(rec.timestamp_s)}] " if show_ts else ""
        self._break_open_rx_line(out_segments)
        raw = rec.raw_bytes
        step = self.HEX_BYTES_PER_LINE
        dir_tag = "tx_dir" if is_tx else "rx_dir"
        dir_prefix = f"[{rec.direction}] "
        if len(raw) <= step:
            if ts_prefix:
                self._emit_segment(ts_prefix, "ts", out_segments)
            self._emit_segment(dir_prefix, dir_tag, out_segments)
            self._emit_segment(format_hex(raw) + "\n", "hex_body", out_segments)
        else:
            for offset in range(0, len(raw), step):
                if ts_prefix:
                    self._emit_segment(ts_prefix, "ts", out_segments)
                self._emit_segment(dir_prefix, dir_tag, out_segments)
                self._emit_segment(
                    format_hex(raw[offset : offset + step]) + "\n",
                    "hex_body",
                    out_segments,
                )

    def _emit_rx_chunk_text(
        self,
        ts_prefix: str,
        text_chunk: str,
        *,
        body_tag: str,
        out_segments: Optional[List[object]],
    ) -> None:
        max_len = self.MAX_RX_LINE_CHARS
        for segment in text_chunk.splitlines(keepends=True):
            has_nl = segment.endswith("\n")
            chunk_text = segment[:-1] if has_nl else segment

            if not chunk_text and has_nl:
                if not self._rx_line_open:
                    if ts_prefix:
                        self._emit_segment(ts_prefix, "ts", out_segments)
                    self._emit_segment("[RX] ", "rx_dir", out_segments)
                end_tag = self._rx_inferred_line_tag if (body_tag == "rx_body" and self._rx_inferred_line_tag) else body_tag
                self._emit_segment("\n", end_tag, out_segments)
                self._rx_line_open = False
                self._rx_line_len = 0
                self._rx_inferred_line_tag = None
                continue

            if chunk_text.startswith(SMART_FRAME_LINE_PREFIXES):
                if self._rx_line_open:
                    self._emit_plain("\n", out_segments)
                    self._rx_line_open = False
                    self._rx_line_len = 0
                self._rx_inferred_line_tag = None
                active_line_tag = "rx_body"
            elif body_tag == "rx_body":
                if self._rx_inferred_line_tag is None:
                    self._rx_inferred_line_tag = infer_esp_log_tag(chunk_text)
                active_line_tag = self._rx_inferred_line_tag or "rx_body"
            else:
                self._rx_inferred_line_tag = None
                active_line_tag = body_tag

            pos = 0
            total = len(chunk_text)
            while pos < total:
                if not self._rx_line_open:
                    if ts_prefix:
                        self._emit_segment(ts_prefix, "ts", out_segments)
                    self._emit_segment("[RX] ", "rx_dir", out_segments)
                    self._rx_line_open = True
                    self._rx_line_len = 0

                room = max(1, max_len - self._rx_line_len)
                part = chunk_text[pos : pos + room]
                pos += len(part)
                is_last = pos >= total

                if is_last and has_nl:
                    self._emit_segment(part + "\n", active_line_tag, out_segments)
                    self._rx_line_open = False
                    self._rx_line_len = 0
                    self._rx_inferred_line_tag = None
                elif (self._rx_line_len + len(part)) >= max_len:
                    self._emit_segment(part + "\n", active_line_tag, out_segments)
                    self._rx_line_open = False
                    self._rx_line_len = 0
                else:
                    self._emit_segment(part, active_line_tag, out_segments)
                    self._rx_line_len += len(part)

    def _emit_sanitized_rx_text(
        self,
        timestamp_s: float,
        decoded: str,
        *,
        show_ts: bool,
        out_segments: Optional[List[object]] = None,
    ) -> None:
        if not decoded:
            return
        ts_prefix = f"[{format_timestamp_ms(timestamp_s)}] " if show_ts else ""
        if "\x1b" not in decoded:
            clean = _sanitize_display_text(decoded)
            if self._rx_line_open and clean.startswith(SMART_FRAME_LINE_PREFIXES):
                self._emit_plain("\n", out_segments)
                self._rx_line_open = False
                self._rx_line_len = 0
                self._rx_ansi_tag = "rx_body"
                self._rx_inferred_line_tag = None
            self._emit_rx_chunk_text(
                ts_prefix,
                clean,
                body_tag=self._rx_ansi_tag,
                out_segments=out_segments,
            )
            if clean.endswith("\n"):
                self._rx_ansi_tag = "rx_body"
                self._rx_inferred_line_tag = None
            return

        segments, final_tag = parse_ansi_sgr_segments(decoded, initial_tag=self._rx_ansi_tag)
        last_clean_line = ""
        for seg_text, seg_tag in segments:
            if not seg_text:
                continue
            clean = _sanitize_display_text(seg_text)
            if self._rx_line_open and clean.startswith(SMART_FRAME_LINE_PREFIXES):
                self._emit_plain("\n", out_segments)
                self._rx_line_open = False
                self._rx_line_len = 0
                self._rx_ansi_tag = "rx_body"
                self._rx_inferred_line_tag = None
            self._emit_rx_chunk_text(
                ts_prefix,
                clean,
                body_tag=seg_tag,
                out_segments=out_segments,
            )
            non_empty = [ln for ln in clean.splitlines() if ln]
            if non_empty:
                last_clean_line = non_empty[-1]
        if decoded.endswith(("\n", "\r")) or last_clean_line.startswith(SMART_FRAME_LINE_PREFIXES):
            self._rx_ansi_tag = "rx_body"
            self._rx_inferred_line_tag = None
        else:
            self._rx_ansi_tag = final_tag

    def _insert_formatted_record(
        self,
        rec: LogRecord,
        *,
        hex_mode: bool,
        show_ts: bool,
        rx_decoder: SmartStreamTextFormatter | IncrementalTextDecoder,
        out_segments: Optional[List[object]] = None,
    ) -> None:
        if hex_mode:
            self._emit_hex_record(rec, show_ts=show_ts, out_segments=out_segments)
            return

        if rec.direction == "TX":
            ts_prefix = f"[{format_timestamp_ms(rec.timestamp_s)}] " if show_ts else ""
            self._break_open_rx_line(out_segments)
            body = _sanitize_display_text(format_smart_text_bytes(rec.raw_bytes, self._encoding))
            if not body:
                return
            if not body.endswith("\n"):
                body += "\n"
            for seg in body.splitlines(keepends=True):
                has_nl = seg.endswith("\n")
                text_part = seg[:-1] if has_nl else seg
                if len(text_part) <= self.MAX_RX_LINE_CHARS:
                    if ts_prefix:
                        self._emit_segment(ts_prefix, "ts", out_segments)
                    self._emit_segment("[TX] ", "tx_dir", out_segments)
                    self._emit_segment(text_part + "\n", "tx_body", out_segments)
                else:
                    for off in range(0, len(text_part), self.MAX_RX_LINE_CHARS):
                        if ts_prefix:
                            self._emit_segment(ts_prefix, "ts", out_segments)
                        self._emit_segment("[TX] ", "tx_dir", out_segments)
                        self._emit_segment(
                            text_part[off : off + self.MAX_RX_LINE_CHARS] + "\n",
                            "tx_body",
                            out_segments,
                        )
            return

        decoded = rx_decoder.feed(rec.raw_bytes)
        if not decoded:
            return
        self._emit_sanitized_rx_text(
            rec.timestamp_s,
            decoded,
            show_ts=show_ts,
            out_segments=out_segments,
        )

    def _record_matches_query(
        self,
        rec: LogRecord,
        q_low: str,
        *,
        hex_mode: bool,
        show_ts: bool,
        check_ts: bool,
    ) -> bool:
        """判断单条 LogRecord 格式化后的显示文本是否包含搜索关键字（不区分大小写）。"""
        if q_low in f"[{rec.direction}] ".lower():
            return True
        raw = rec.raw_bytes
        if hex_mode:
            if q_low in format_hex(raw).lower():
                return True
        else:
            body_text: Optional[str] = None
            if b"\xaa\x55" not in raw and _PLAIN_BINARY_CTRL_RE.search(raw) is None:
                try:
                    decoded = raw.decode(self._encoding.value, errors="strict")
                    if "\ufffd" not in decoded:
                        body_text = _sanitize_display_text(strip_ansi_text(decoded))
                except UnicodeDecodeError:
                    body_text = None
            if body_text is None:
                body_text = _sanitize_display_text(
                    format_smart_text_bytes(raw, self._encoding)
                )
            if q_low in body_text.lower():
                return True
        if show_ts and check_ts:
            if q_low in f"[{format_timestamp_ms(rec.timestamp_s)}] ".lower():
                return True
        return False

    def _collect_tail_entries(
        self,
        *,
        hex_mode: bool,
        show_rx: bool,
        show_tx: bool,
        search_query: str = "",
    ) -> List[tuple]:
        """从全量无损 `_records` 与 `_sys_entries` 尾部按单调序号 O(Window) 逆向归并最新可见条目；搜索时额外包含全缓冲匹配项。"""
        rec_iter = zip(reversed(self._record_seqs), reversed(self._records))
        sys_iter = reversed(self._sys_entries)
        cur_rec = next(rec_iter, None)
        cur_sys = next(sys_iter, None)

        has_query = bool(search_query)
        line_limit = 3200 if has_query else self.MAX_TEXT_LINES
        entry_limit = 3200 if has_query else self.MAX_DISPLAY_ENTRIES

        tail_entries: List[tuple] = []
        accumulated_lines = 0
        min_tail_seq: Optional[int] = None

        while cur_rec is not None or cur_sys is not None:
            take_sys = False
            if cur_rec is None:
                take_sys = True
            elif cur_sys is not None and cur_sys[0] >= cur_rec[0]:
                take_sys = True

            if take_sys:
                assert cur_sys is not None
                seq, ts_s, msg, lvl = cur_sys
                tail_entries.append(("sys", ts_s, msg, lvl))
                min_tail_seq = seq
                accumulated_lines += 1
                cur_sys = next(sys_iter, None)
            else:
                assert cur_rec is not None
                seq, rec = cur_rec
                cur_rec = next(rec_iter, None)
                est = self._estimate_record_lines(
                    rec, hex_mode=hex_mode, show_rx=show_rx, show_tx=show_tx
                )
                if est == 0:
                    continue
                tail_entries.append(("rec", rec))
                min_tail_seq = seq
                accumulated_lines += est

            if accumulated_lines >= line_limit or len(tail_entries) >= entry_limit:
                break

        tail_entries.reverse()

        if not has_query or (cur_rec is None and cur_sys is None) or min_tail_seq is None:
            return tail_entries

        # 存在超出尾部窗口的更早历史记录时，顺向扫描 seq < min_tail_seq 的全量缓冲并提取所有匹配项
        q_low = search_query.lower()
        show_ts = bool(self._show_ts_var.get())
        check_ts = show_ts and any(ch in q_low for ch in "0123456789:.")

        fwd_rec_iter = zip(self._record_seqs, self._records)
        fwd_sys_iter = iter(self._sys_entries)
        f_rec = next(fwd_rec_iter, None)
        f_sys = next(fwd_sys_iter, None)

        head_matches: List[tuple] = []
        head_lines = 0
        max_head_lines = max(500, self.TRIM_TARGET_LINES - 500)

        while f_rec is not None or f_sys is not None:
            if f_rec is not None and f_rec[0] >= min_tail_seq:
                f_rec = None
            if f_sys is not None and f_sys[0] >= min_tail_seq:
                f_sys = None
            if f_rec is None and f_sys is None:
                break

            take_sys = False
            if f_rec is None:
                take_sys = True
            elif f_sys is not None and f_sys[0] <= f_rec[0]:
                take_sys = True

            if take_sys:
                assert f_sys is not None
                _seq, ts_s, msg, lvl = f_sys
                f_sys = next(fwd_sys_iter, None)
                safe_msg = _sanitize_display_text(msg).lower()
                matched = (q_low in safe_msg) or (q_low in "[sys] ")
                if not matched and check_ts:
                    matched = q_low in f"[{format_timestamp_ms(ts_s)}] ".lower()
                if matched:
                    head_matches.append(("sys", ts_s, msg, lvl))
                    head_lines += 1
            else:
                assert f_rec is not None
                _seq, rec = f_rec
                f_rec = next(fwd_rec_iter, None)
                est = self._estimate_record_lines(
                    rec, hex_mode=hex_mode, show_rx=show_rx, show_tx=show_tx
                )
                if est == 0:
                    continue
                if self._record_matches_query(
                    rec,
                    q_low,
                    hex_mode=hex_mode,
                    show_ts=show_ts,
                    check_ts=check_ts,
                ):
                    head_matches.append(("rec", rec))
                    head_lines += est

            if len(head_matches) >= self.MAX_SEARCH_MATCHES or head_lines >= max_head_lines:
                break

        if not head_matches:
            return tail_entries

        # 确保 head_matches + tail_entries 总行数不超过 TRIM_TARGET_LINES，防止顶部匹配项被裁剪
        allowed_tail_lines = max(200, self.TRIM_TARGET_LINES - head_lines)
        if accumulated_lines > allowed_tail_lines and tail_entries:
            kept_tail: List[tuple] = []
            kept_lines = 0
            for entry in reversed(tail_entries):
                if entry[0] == "sys":
                    est = 1
                else:
                    est = self._estimate_record_lines(
                        entry[1], hex_mode=hex_mode, show_rx=show_rx, show_tx=show_tx
                    )
                if kept_lines + est > allowed_tail_lines and kept_tail:
                    if entry[0] == "rec" and self._record_matches_query(
                        entry[1], q_low, hex_mode=hex_mode, show_ts=show_ts, check_ts=check_ts
                    ):
                        kept_tail.append(entry)
                        kept_lines += est
                    continue
                kept_tail.append(entry)
                kept_lines += est
            kept_tail.reverse()
            tail_entries = kept_tail

        return head_matches + tail_entries

    def _rerender_all_records(self, *, from_search: bool = False) -> None:
        """基于全量无损 _records + _sys_entries 尾部窗口重渲染（切 HEX/UTF-8/GBK/方向过滤/全速/全缓冲搜索 零损失）。"""
        self._pending_rx_display_entry = None
        hex_mode = self._rx_mode_var.get() == "hex"
        show_ts = bool(self._show_ts_var.get())
        show_rx = self._dir_filter in ("all", "rx")
        show_tx = self._dir_filter in ("all", "tx")
        active_query = self._get_active_search_query()

        tail_entries = self._collect_tail_entries(
            hex_mode=hex_mode,
            show_rx=show_rx,
            show_tx=show_tx,
            search_query=active_query,
        )

        self._rx_decoder = SmartStreamTextFormatter(
            self._encoding,
            preserve_ansi=True,
        )
        self._rx_ansi_tag = "rx_body"
        self._rx_inferred_line_tag = None
        self._rx_line_open = False
        self._rx_line_len = 0

        out_segments: List[object] = []
        self._in_rerender = True
        self._rx_text.configure(state="normal")
        try:
            self._rx_text.delete("1.0", tk.END)
            for entry in tail_entries:
                if entry[0] == "sys":
                    _, ts_s, msg, lvl = entry
                    self._insert_system_entry(
                        ts_s,
                        msg,
                        lvl,
                        show_ts=show_ts,
                        out_segments=out_segments,
                    )
                else:
                    rec = entry[1]
                    self._insert_formatted_record(
                        rec,
                        hex_mode=hex_mode,
                        show_ts=show_ts,
                        rx_decoder=self._rx_decoder,
                        out_segments=out_segments,
                    )
                if len(out_segments) >= 4000:
                    self._rx_text.insert(tk.END, *out_segments)
                    out_segments.clear()
            if out_segments:
                self._rx_text.insert(tk.END, *out_segments)
                out_segments.clear()
            self._trim_text_lines_if_needed()
        finally:
            self._rx_text.configure(state="disabled")
            self._in_rerender = False

        self._last_rendered_search_query = active_query
        self._last_full_render_seq = self._event_seq
        self._has_unrendered_records = len(tail_entries) < (
            len(self._records) + len(self._sys_entries)
        )

        if not from_search:
            if active_query:
                self._refresh_search_highlights(
                    jump_to_first=False,
                    allow_buffer_expand=False,
                )
            elif not self._pause_scroll_var.get():
                self._rx_text.see(tk.END)

    def _trim_text_lines_if_needed(self) -> int:
        """限制 tk.Text 最大行数，超出 MAX_TEXT_LINES (5200) 时裁剪至 TRIM_TARGET_LINES (5000)，返回裁剪行数。"""
        end_index = self._rx_text.index("end-1c")
        try:
            line_count = int(end_index.split(".")[0])
        except (ValueError, IndexError):
            return 0
        if line_count > self.MAX_TEXT_LINES:
            excess = line_count - self.TRIM_TARGET_LINES
            self._rx_text.delete("1.0", f"{excess + 1}.0")
            self._has_unrendered_records = True
            return excess
        return 0

    # ------------------------------------------------------------------
    # 发送区校验、快捷预设、定时发送与日志导出
    # ------------------------------------------------------------------
    def _on_encoding_selected(self, _event: tk.Event) -> None:
        enc = TextEncoding.GBK if self._enc_var.get().upper() == "GBK" else TextEncoding.UTF8
        self._encoding = enc
        self._rerender_all_records()
        self._validate_tx_input()
        if self._on_encoding_change is not None:
            self._on_encoding_change(enc)
        self._notify(f"已切换终端编码为 {enc.value.upper()}（基于原始字节无损重译）")

    def _on_tx_mode_change(self) -> None:
        is_hex = self._tx_mode_var.get() == "hex"
        self._crlf_chk.configure(state="disabled" if is_hex else "normal")
        self._validate_tx_input()

    def _get_tx_raw_text(self) -> str:
        return self._tx_input.get("1.0", "end-1c")

    def _validate_tx_input(self) -> bool:
        """实时校验发送区内容；HEX 模式下调用 core.codec.validate_hex_string 给出精确中文提示。"""
        content = self._get_tx_raw_text()
        is_hex = self._tx_mode_var.get() == "hex"

        if is_hex:
            if not content.strip():
                self._hex_valid = False
                self._validation_lbl.configure(
                    text="HEX 模式：请输入如 AA 55 01 02（空格分隔或偶数位）",
                    foreground=THEME.text_muted,
                )
                return False

            ok, err_zh = validate_hex_string(content)
            if ok:
                try:
                    raw = parse_hex_string(content)
                    self._hex_valid = True
                    self._validation_lbl.configure(
                        text=f"✓ HEX 校验通过 ({len(raw)} 字节)",
                        foreground=THEME.success_text,
                    )
                    return True
                except HexValidationError as exc:
                    ok = False
                    err_zh = exc.message_zh

            self._hex_valid = False
            self._validation_lbl.configure(
                text=f"✗ {err_zh}",
                foreground=THEME.danger,
            )
            return False

        self._hex_valid = True
        try:
            encoded_len = len(content.encode(self._encoding.value))
            self._validation_lbl.configure(
                text=f"文本模式 ({self._encoding.value.upper()}) · {encoded_len} 字节",
                foreground=THEME.text_muted,
            )
            return True
        except UnicodeEncodeError:
            self._validation_lbl.configure(
                text=f"✗ 包含 {self._encoding.value.upper()} 无法编码的字符，请切回 UTF-8",
                foreground=THEME.danger,
            )
            return False

    def _on_ctrl_enter(self, _event: tk.Event) -> str:
        self._on_send_click()
        return "break"

    def _on_send_click(self, from_timer: bool = False) -> bool:
        content = self._get_tx_raw_text()
        is_hex = self._tx_mode_var.get() == "hex"

        if not self._validate_tx_input():
            if from_timer:
                self.stop_timed_send()
                return False
            if is_hex:
                _, err_zh = validate_hex_string(content)
                msg = err_zh if (err_zh and content.strip()) else "HEX 发送内容不能为空。"
                self._validation_lbl.configure(text=f"✗ {msg}", foreground=THEME.danger)
                messagebox.showwarning("HEX 格式校验未通过", msg, parent=self)
            else:
                msg = f"包含 {self._encoding.value.upper()} 无法编码的字符，请切回 UTF-8 或删除不支持的字符。"
                messagebox.showwarning("文本编码校验未通过", msg, parent=self)
            return False

        if is_hex:
            ok = self._on_send_hex(content)
            if not ok and from_timer and not self._connected:
                self.stop_timed_send()
            return ok

        if not content and not self._crlf_var.get():
            if from_timer:
                self.stop_timed_send()
            self._notify("发送内容为空，已跳过发送")
            return False
        ok = self._on_send_text(content, self._encoding, bool(self._crlf_var.get()))
        if not ok and from_timer and not self._connected:
            self.stop_timed_send()
        return ok

    def _apply_preset(self, preset: QuickPreset) -> None:
        """填入快捷指令预设；若串口已连接则一键立即发送。"""
        self._tx_mode_var.set("hex" if preset.hex_mode else "text")
        if not preset.hex_mode:
            self._crlf_var.set(preset.append_crlf)
        self._on_tx_mode_change()

        self._tx_input.delete("1.0", tk.END)
        self._tx_input.insert("1.0", preset.payload)
        valid = self._validate_tx_input()

        if self._connected and valid:
            self._on_send_click()
        else:
            self._notify(f"已填入快捷预设「{preset.label}」（连接串口后点击发送）")

    def apply_esp_at_preset(self, index_or_payload: int | str) -> bool:
        """填入并发送指定的 ESP-AT 指令预设（支持 0-based 索引或命令字符串如 'AT+GMR'）。"""
        chosen: Optional[QuickPreset] = None
        if isinstance(index_or_payload, int):
            if 0 <= index_or_payload < len(self._esp_at_presets):
                chosen = self._esp_at_presets[index_or_payload]
        else:
            target = str(index_or_payload).strip()
            for item in self._esp_at_presets:
                if item.payload == target or item.label == target:
                    chosen = item
                    break
        if chosen is None:
            return False
        self._apply_preset(chosen)
        return True

    def _save_current_as_custom_preset(self) -> None:
        content = self._get_tx_raw_text().strip()
        if not content:
            messagebox.showinfo("提示", "请先在下方发送框输入指令内容，再点击保存为自定义预设。", parent=self)
            return
        is_hex = self._tx_mode_var.get() == "hex"
        if is_hex:
            ok, err_zh = validate_hex_string(content)
            if not ok:
                messagebox.showwarning("无法保存预设", f"当前 HEX 内容不合法：\n{err_zh}", parent=self)
                return
        slot = self._custom_slot_cursor % len(self._custom_presets)
        self._custom_slot_cursor += 1
        tag = f"自定义{slot + 1}"
        self._custom_presets[slot] = QuickPreset(
            label=tag,
            payload=content,
            hex_mode=is_hex,
            append_crlf=bool(self._crlf_var.get()),
        )
        if slot < len(self._custom_btns):
            self._custom_btns[slot].configure(text=tag)
        self._relayout_preset_bar(force=True)
        if self._on_presets_changed is not None:
            self._on_presets_changed(self.export_custom_presets())
        self._notify(f"已将当前发送内容保存到快捷按钮「{tag}」")

    def _on_timer_toggle(self) -> None:
        if self._timer_var.get():
            if not self._connected:
                self._timer_var.set(False)
                messagebox.showinfo("请先打开串口", "请先连接串口或 VIRTUAL-MCU，再开启定时发送。", parent=self)
                return
            interval = self._parse_timer_interval()
            if interval is None:
                self._timer_var.set(False)
                return
            if not self._validate_tx_input():
                self._timer_var.set(False)
                messagebox.showwarning("定时发送未启动", "发送区内容校验未通过，请先修正后再开启定时发送。", parent=self)
                return
            self._timer_backoff_active = False
            self._notify(f"已开启定时发送（每 {interval} ms）")
            self._schedule_next_timer(interval)
        else:
            self.stop_timed_send()
            self._notify("已停止定时发送")

    def _parse_timer_interval(self) -> Optional[int]:
        raw = self._timer_ms_var.get().strip()
        try:
            ms = int(raw)
        except ValueError:
            messagebox.showwarning("间隔无效", "定时发送间隔必须为正整数（毫秒）。", parent=self)
            return None
        interval_ms = max(self.MIN_TIMER_MS, min(self.MAX_TIMER_MS, ms))
        if interval_ms != ms:
            self._timer_ms_var.set(str(interval_ms))
        return interval_ms

    def _schedule_next_timer(self, interval_ms: int) -> None:
        if self._timer_after_id is not None:
            try:
                self.after_cancel(self._timer_after_id)
            except Exception:
                pass
        self._last_timer_delay_ms = int(interval_ms)
        self._timer_after_id = self.after(interval_ms, self._timed_send_tick)

    def _timed_send_tick(self) -> None:
        if self._timer_after_id is not None:
            try:
                self.after_cancel(self._timer_after_id)
            except Exception:
                pass
            self._timer_after_id = None
        if not self._timer_var.get() or not self._connected:
            self.stop_timed_send()
            return
        interval = self._parse_timer_interval()
        if interval is None:
            self.stop_timed_send()
            return
        ok = self._on_send_click(from_timer=True)
        if not ok and (not self._connected or not self._timer_var.get()):
            self.stop_timed_send()
            return
        if self._timer_var.get() and self._connected:
            if ok:
                self._timer_backoff_active = False
                next_delay_ms = interval
            else:
                # 仅在 WRITE_TIMEOUT 等可恢复发送失败且保持连接/定时开启时短暂退避，避免高频锁死主线程
                self._timer_backoff_active = True
                next_delay_ms = max(interval, self.TIMER_TIMEOUT_BACKOFF_MS)
            self._schedule_next_timer(next_delay_ms)

    def _set_export_buttons_state(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        self._export_txt_btn.configure(state=state)
        self._export_csv_btn.configure(state=state)

    def _start_background_export(
        self,
        export_fn: Callable[[], int],
        *,
        start_status: str,
        success_status: Callable[[int], str],
        success_dialog: Callable[[int], str],
        error_prefix: str,
        show_dialog: bool = True,
        on_finished: Optional[Callable[[Optional[int], Optional[Exception]], None]] = None,
    ) -> threading.Thread:
        """在后台守护线程中执行日志导出，绝不在工作线程中调用任何 Tk API。"""
        self._exporting = True
        self._set_export_buttons_state(False)
        self._notify(start_status)

        done_event = threading.Event()
        result: dict[str, object] = {"count": None, "err": None}

        def _finish_on_ui(count: Optional[int], err: Optional[Exception]) -> None:
            try:
                if not self.winfo_exists():
                    return
                self._exporting = False
                self._set_export_buttons_state(True)
            except tk.TclError:
                self._exporting = False
                return

            if err is not None:
                self._notify(f"{error_prefix}：{err}")
                if show_dialog:
                    try:
                        messagebox.showerror("导出失败", f"{error_prefix}：\n{err}", parent=self)
                    except tk.TclError:
                        pass
            else:
                written = 0 if count is None else count
                self._notify(success_status(written))
                if show_dialog:
                    try:
                        messagebox.showinfo("导出成功", success_dialog(written), parent=self)
                    except tk.TclError:
                        pass

            if on_finished is not None:
                on_finished(count, err)

        def _poll_done() -> None:
            try:
                if not self.winfo_exists():
                    self._exporting = False
                    return
                if not done_event.is_set():
                    self.after(20, _poll_done)
                    return
            except tk.TclError:
                self._exporting = False
                return
            count = result["count"]
            err = result["err"]
            self.after(0, _finish_on_ui, count, err)

        def _worker() -> None:
            try:
                result["count"] = export_fn()
            except Exception as exc:
                result["err"] = exc
            finally:
                done_event.set()

        worker = threading.Thread(target=_worker, name="log-export-worker", daemon=True)
        worker.start()
        try:
            self.after(20, _poll_done)
        except tk.TclError:
            self._exporting = False
        return worker

    def _on_export_txt(self) -> None:
        if self._exporting:
            return
        if not self._records:
            messagebox.showinfo("提示", "当前暂无可导出的收发日志。", parent=self)
            return
        default_name = f"serial_log_{time.strftime('%Y%m%d_%H%M%S')}.txt"
        path = filedialog.asksaveasfilename(
            parent=self,
            title="导出终端日志 (.txt)",
            defaultextension=".txt",
            initialfile=default_name,
            filetypes=[("文本日志", "*.txt"), ("所有文件", "*.*")],
        )
        if not path:
            return
        records_snapshot = list(self._records)
        hex_mode = self._rx_mode_var.get() == "hex"
        encoding = self._encoding
        include_timestamp = bool(self._show_ts_var.get())
        file_name = Path(path).name

        self._start_background_export(
            lambda: export_logs_txt(
                path,
                records_snapshot,
                hex_mode=hex_mode,
                encoding=encoding,
                include_timestamp=include_timestamp,
            ),
            start_status=f"正在后台导出 {len(records_snapshot)} 条 TXT 日志到 {file_name}…",
            success_status=lambda count: f"已导出 {count} 条日志到 {file_name}",
            success_dialog=lambda count: f"成功导出 {count} 条日志到：\n{path}",
            error_prefix="导出 TXT 日志失败",
        )

    def _on_export_csv(self) -> None:
        if self._exporting:
            return
        if not self._records:
            messagebox.showinfo("提示", "当前暂无可导出的收发日志。", parent=self)
            return
        default_name = f"serial_log_{time.strftime('%Y%m%d_%H%M%S')}.csv"
        path = filedialog.asksaveasfilename(
            parent=self,
            title="导出终端日志 (.csv，Excel 直接可读)",
            defaultextension=".csv",
            initialfile=default_name,
            filetypes=[("CSV 表格", "*.csv"), ("所有文件", "*.*")],
        )
        if not path:
            return
        records_snapshot = list(self._records)
        encoding = self._encoding
        file_name = Path(path).name

        self._start_background_export(
            lambda: export_logs_csv(path, records_snapshot, encoding=encoding),
            start_status=f"正在后台导出 {len(records_snapshot)} 条 CSV 日志到 {file_name}…",
            success_status=lambda count: f"已导出 {count} 条 CSV 日志到 {file_name}",
            success_dialog=lambda count: f"成功导出 {count} 条日志（含 HEX 与文本双列）到：\n{path}",
            error_prefix="导出 CSV 日志失败",
        )

    def _notify(self, msg: str) -> None:
        if self._on_status is not None:
            self._on_status(msg)
