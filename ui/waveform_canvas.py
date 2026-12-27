"""4 通道高帧率 Canvas 示波器组件 + Pillow 离屏 PNG 导出 + 波形回放控制条（Anthropic 暖象牙风 + 高 DPI 适配）。

设计要点（供大一萌新答辩讲解）：
1. 高帧率秘诀：初始化时预先在 tk.Canvas 上创建 4 条折线（polyline）和网格线，
   每帧重绘仅调用 `canvas.coords()` 原地更新顶点坐标，避免反复删建图元导致卡顿。
2. 多量纲同屏归一化：温度(~25℃)、电压(~3.3V)、转速(~1200RPM) 数量级相差数百倍，
   开启“归一化”后每路信号各自缩放到 0%~100% 纵轴区间，4 条波形清晰舒展，
   同时图例区保留真实物理数值与最小/最大值范围。
3. 离屏 PNG 导出：纯 Pillow (`Image` + `ImageDraw`) 在内存中按 Anthropic 暖象牙编辑风格高清重绘，
   100% 使用无衬线字体 (`Noto Sans SC Medium` / `Noto Sans SC` / `Poppins Medium`)，
   绝不依赖截屏 `ImageGrab`，即使窗口被遮挡或隐藏也能导出清晰图片。
"""

from __future__ import annotations

from collections import deque
import math
from pathlib import Path
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Callable, List, Optional, Sequence, Tuple

try:
    from PIL import Image, ImageDraw, ImageFont

    HAS_PILLOW: bool = True
except ImportError:
    Image = None  # type: ignore[assignment]
    ImageDraw = None  # type: ignore[assignment]
    ImageFont = None  # type: ignore[assignment]
    HAS_PILLOW = False

from core.codec import format_timestamp_ms
from core.models import (
    DEFAULT_CHANNEL_NAMES,
    DEFAULT_CHANNEL_UNITS,
    SensorSample,
)
from core.recorder import StreamingWaveformRecorder, WaveformPlayback, save_waveform_csv
from ui.theme import (
    FONTS,
    PALETTE_DARK,
    PALETTE_LIGHT,
    THEME,
    dp,
    dp_f,
    ensure_dpi_scaling,
    find_chinese_font_path,
    find_latin_medium_font_path,
    find_medium_font_path,
    get_dpi_scale,
    register_channel_check_style,
)


def _format_num(value: float) -> str:
    """将浮点数格式化为紧凑易读的工程数值文本。"""
    if not math.isfinite(value):
        return "--"
    av = abs(value)
    if av >= 1000.0:
        return f"{value:.1f}"
    if av >= 10.0:
        return f"{value:.2f}"
    return f"{value:.3f}"


def _format_axis_tick(value: float, normalized: bool) -> str:
    """格式化坐标轴刻度标签。"""
    if normalized:
        return f"{value:.0f}%"
    av = abs(value)
    if av >= 10000.0:
        return f"{value:.0f}"
    if av >= 100.0:
        return f"{value:.1f}"
    if av >= 1.0 or av == 0.0:
        return f"{value:.2f}"
    return f"{value:.3f}"


class WaveformCanvas(ttk.Frame):
    """4 通道高帧率示波器 + 工具栏 + Pillow PNG 离屏导出 + 回放控制条。"""

    WINDOW_CHOICES: Tuple[int, ...] = (100, 300, 600, 1200)
    FPS_CHOICES: Tuple[int, ...] = (60, 30)
    SPEED_CHOICES: Tuple[str, ...] = ("0.25x", "0.5x", "1.0x", "2.0x", "4.0x")

    # 基准逻辑画布边距（96 DPI，初始化时统一经 dp() 换算）
    BASE_PAD_LEFT = 68
    BASE_PAD_RIGHT = 20
    BASE_PAD_TOP = 26
    BASE_PAD_BOTTOM = 32

    Y_GRID_COUNT = 5  # 0%, 25%, 50%, 75%, 100%
    X_GRID_COUNT = 6

    def __init__(
        self,
        master: tk.Misc,
        channel_names: Tuple[str, str, str, str] = DEFAULT_CHANNEL_NAMES,
        channel_units: Tuple[str, str, str, str] = DEFAULT_CHANNEL_UNITS,
        channel_colors: Tuple[str, str, str, str] = THEME.channel_colors,
        max_buffer_points: int = 10000,
        default_window_points: int = 300,
        on_status: Optional[Callable[[str], None]] = None,
        on_fps_target_change: Optional[Callable[[int], None]] = None,
        default_target_fps: int = 60,
    ) -> None:
        # 独立实例化（如自动化单测 T16）时自动确保 DPI 与无衬线字体就绪
        ensure_dpi_scaling(master)
        super().__init__(master, style="TFrame")

        self._default_channel_names: Tuple[str, str, str, str] = tuple(channel_names)  # type: ignore[assignment]
        self._channel_names: Tuple[str, str, str, str] = tuple(channel_names)  # type: ignore[assignment]
        self._channel_units: Tuple[str, str, str, str] = tuple(channel_units)  # type: ignore[assignment]
        self._use_theme_channel_colors: bool = tuple(channel_colors) in (
            PALETTE_LIGHT.channel_colors,
            PALETTE_DARK.channel_colors,
        )
        self._channel_colors: Tuple[str, str, str, str] = (
            THEME.channel_colors
            if self._use_theme_channel_colors
            else tuple(channel_colors)  # type: ignore[assignment]
        )
        self._channel_text_colors: Tuple[str, str, str, str] = (
            THEME.channel_text_colors
            if self._use_theme_channel_colors
            else tuple(channel_colors)  # type: ignore[assignment]
        )
        self._on_status = on_status
        self._on_fps_target_change = on_fps_target_change
        default_fps_int = int(default_target_fps)
        self._target_fps: int = (
            default_fps_int if default_fps_int in self.FPS_CHOICES else self.FPS_CHOICES[0]
        )

        # 缓存当前 DPI 下的物理像素边距与线宽，保证高帧率重绘零额外开销
        scale = get_dpi_scale()
        self._pad_left = dp(self.BASE_PAD_LEFT)
        self._pad_right = dp(self.BASE_PAD_RIGHT)
        self._pad_top = dp(self.BASE_PAD_TOP)
        self._pad_bottom = dp(self.BASE_PAD_BOTTOM)
        self._line_width = max(2, int(round(1.8 * scale)))
        self._dot_radius = dp_f(4.0)
        self._dot_outline_w = max(1, int(round(1.2 * scale)))

        # 核心数据缓存：使用有界双端队列防止长时间高速运行内存泄漏
        self._max_buffer_points = max(200, int(max_buffer_points))
        self._live_buffer: deque[SensorSample] = deque(maxlen=self._max_buffer_points)
        self._frozen_view: List[SensorSample] = []
        self._window_points = max(20, int(default_window_points))

        # 视图与缩放状态
        self._paused: bool = False
        self._channel_visible: List[bool] = [True, True, True, True]
        self._auto_y: bool = True
        self._normalized: bool = True  # 默认归一化，确保 25℃/3.3V/1200RPM 同屏清晰可见
        self._y_min: float = -10.0
        self._y_max: float = 100.0
        self._dirty: bool = True

        # 水平左右滑动/历史回看状态（0 = 贴合最新实时边缘，> 0 = 向左回看的历史偏移点数）
        self._pan_offset: int = 0
        self._was_live_before_pause: bool = True
        self._paused_panned: bool = False
        self._drag_active: bool = False
        self._drag_start_x: float = 0.0
        self._drag_start_pan: int = 0
        self._drag_start_pb_idx: int = 0
        self._last_hscroll_range: Optional[Tuple[float, float]] = None
        self._last_live_btn_active: Optional[bool] = None

        # 回放控制器与进度条拖拽防重入保护
        self._playback = WaveformPlayback()
        self._playback_mode: bool = False
        self._playback_window: List[SensorSample] = []
        self._slider_dragging: bool = False
        self._slider_programmatic: bool = False

        # 流式落盘波形录制器（绕过 10,000 点内存环形缓冲上限，支持长时间无损录制）
        self._stream_recorder = StreamingWaveformRecorder()
        self._last_rec_ui_t: float = 0.0
        self._last_rec_ui_count: int = 0

        # FPS 统计与布局缓存
        self._render_times: deque[float] = deque(maxlen=60)
        self._fps: float = 0.0
        self._last_fps_ui_t: float = 0.0
        self._last_canvas_size: Tuple[int, int] = (0, 0)
        self._last_rendered_samples: List[SensorSample] = []

        # 卡片外框（#FAF9F5 + 1px #D1CFC5 发丝边）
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
        self._card.grid_rowconfigure(4, weight=1, minsize=dp(180))

        # 确保独立模式下通道复选框样式存在
        self._ensure_channel_check_styles()

        # 构建界面
        self._build_toolbar()
        self._build_channel_bar()
        self._build_canvas()
        self._build_playback_bar()

        # 初始状态同步
        self._sync_y_entries_state()
        self._update_playback_controls()

    def _ensure_channel_check_styles(self) -> None:
        """确保 4 路自定义通道复选框样式与实际传入的 channel_colors 保持同步。"""
        for idx, ch_color in enumerate(self._channel_colors):
            register_channel_check_style(self, idx, ch_color)

    # ------------------------------------------------------------------
    # UI 构建区域
    # ------------------------------------------------------------------
    def _build_toolbar(self) -> None:
        bar = ttk.Frame(self._card, style="Card.TFrame", padding=(dp(8), dp(4)))
        self._toolbar = bar
        bar.grid(row=0, column=0, sticky="ew")

        # 左侧语义圆点 + 标题
        dot_s = dp(8)
        self._title_dot = tk.Canvas(
            bar,
            width=dot_s,
            height=dot_s,
            bg=THEME.bg_card,
            highlightthickness=0,
            bd=0,
        )
        self._title_dot_id = self._title_dot.create_oval(
            1, 1, dot_s - 1, dot_s - 1, fill=THEME.accent, outline="",
        )
        self._title_dot.pack(side=tk.LEFT, padx=(0, dp(5)))

        self._title_lbl = ttk.Label(
            bar,
            text="波形示波器",
            style="CardTitle.TLabel",
        )
        self._title_lbl.pack(side=tk.LEFT, padx=(0, dp(6)))

        self._pause_btn = ttk.Button(
            bar,
            text="暂停",
            style="Tool.TButton",
            command=self._toggle_pause,
        )
        self._pause_btn.pack(side=tk.LEFT, padx=dp(2))

        self._auto_y_var = tk.BooleanVar(value=self._auto_y)
        self._auto_y_chk = ttk.Checkbutton(
            bar,
            text="自动Y",
            variable=self._auto_y_var,
            style="Card.TCheckbutton",
            command=self._on_auto_y_toggle,
        )
        self._auto_y_chk.pack(side=tk.LEFT, padx=(dp(4), dp(2)))

        self._norm_var = tk.BooleanVar(value=self._normalized)
        self._norm_chk = ttk.Checkbutton(
            bar,
            text="归一化",
            variable=self._norm_var,
            style="Card.TCheckbutton",
            command=self._on_norm_toggle,
        )
        self._norm_chk.pack(side=tk.LEFT, padx=(dp(2), dp(4)))

        # 手动 Y 范围微调区
        ttk.Label(bar, text="Y:", style="CardMuted.TLabel").pack(side=tk.LEFT, padx=(dp(1), dp(1)))
        self._ymin_var = tk.StringVar(value=f"{self._y_min:g}")
        self._ymax_var = tk.StringVar(value=f"{self._y_max:g}")
        self._ymin_entry = ttk.Entry(bar, textvariable=self._ymin_var, width=4, font=FONTS.small)
        self._ymin_entry.pack(side=tk.LEFT, padx=dp(1))
        ttk.Label(bar, text="~", style="CardMuted.TLabel").pack(side=tk.LEFT, padx=dp(1))
        self._ymax_entry = ttk.Entry(bar, textvariable=self._ymax_var, width=4, font=FONTS.small)
        self._ymax_entry.pack(side=tk.LEFT, padx=dp(1))
        self._ymin_entry.bind("<Return>", lambda _e: self._apply_manual_y())
        self._ymax_entry.bind("<Return>", lambda _e: self._apply_manual_y())

        self._apply_y_btn = ttk.Button(
            bar,
            text="应用",
            style="Tool.TButton",
            command=self._apply_manual_y,
        )
        self._apply_y_btn.pack(side=tk.LEFT, padx=(dp(2), dp(5)))

        # X 窗口点数选择器
        ttk.Label(bar, text="点数:", style="CardMuted.TLabel").pack(side=tk.LEFT, padx=(0, dp(2)))
        self._win_var = tk.StringVar(value=str(self._window_points))
        self._win_combo = ttk.Combobox(
            bar,
            textvariable=self._win_var,
            values=[str(n) for n in self.WINDOW_CHOICES],
            state="readonly",
            width=4,
            font=FONTS.small,
        )
        self._win_combo.pack(side=tk.LEFT, padx=(0, dp(3)))
        self._win_combo.bind("<<ComboboxSelected>>", self._on_window_points_change)

        # 目标帧率选择器（内部沿用 60/30 节拍，界面显示 50 FPS / 30 FPS；因实测 60 档最高仅能稳定跑到约 50 FPS，故标注为 50 FPS）
        ttk.Label(bar, text="帧率:", style="CardMuted.TLabel").pack(side=tk.LEFT, padx=(dp(2), dp(2)))
        self._fps_target_var = tk.StringVar(value=self._fps_label(self._target_fps))
        self._fps_combo = ttk.Combobox(
            bar,
            textvariable=self._fps_target_var,
            values=[self._fps_label(fps) for fps in self.FPS_CHOICES],
            state="readonly",
            width=5,
            font=FONTS.small,
        )
        self._fps_combo.pack(side=tk.LEFT, padx=(0, dp(2)))
        self._fps_combo.bind("<<ComboboxSelected>>", self._on_target_fps_selected)

        # 右侧操作按钮（清空 / 流式录制CSV / 保存CSV / 导出PNG）
        ttk.Button(
            bar,
            text="导出 PNG",
            style="Primary.TButton",
            command=self._on_export_png_click,
        ).pack(side=tk.RIGHT, padx=(dp(2), 0))

        ttk.Button(
            bar,
            text="保存 CSV",
            style="Tool.TButton",
            command=self._on_save_csv_click,
        ).pack(side=tk.RIGHT, padx=dp(2))

        self._record_btn = ttk.Button(
            bar,
            text="● 录制CSV",
            style="Tool.TButton",
            command=self._on_record_csv_toggle,
        )
        self._record_btn.pack(side=tk.RIGHT, padx=dp(2))

        ttk.Button(
            bar,
            text="清空",
            style="Tool.TButton",
            command=self.clear,
        ).pack(side=tk.RIGHT, padx=dp(2))

        # 顶部分割发丝线
        self._div_top = tk.Frame(self._card, bg=THEME.border_faint, height=1)
        self._div_top.grid(row=1, column=0, sticky="ew")

    def _build_channel_bar(self) -> None:
        bar = ttk.Frame(self._card, style="Soft.TFrame", padding=(dp(10), dp(4)))
        bar.grid(row=2, column=0, sticky="ew")

        self._ch_chips: List[tk.Frame] = []
        self._ch_swatches: List[tk.Frame] = []
        self._ch_vars: List[tk.BooleanVar] = []
        self._ch_chk_widgets: List[ttk.Checkbutton] = []
        self._ch_val_labels: List[tk.Label] = []

        for idx in range(4):
            chip = tk.Frame(
                bar,
                bg=THEME.bg_input,
                highlightbackground=THEME.border,
                highlightthickness=1,
                padx=dp(7),
                pady=dp(2),
            )
            chip.pack(side=tk.LEFT, padx=(0, dp(8)))
            self._ch_chips.append(chip)

            # 左侧通道色标
            swatch = tk.Frame(chip, bg=self._channel_colors[idx], width=dp(4), height=dp(16))
            swatch.pack(side=tk.LEFT, fill=tk.Y, padx=(0, dp(6)))
            self._ch_swatches.append(swatch)

            var = tk.BooleanVar(value=True)
            self._ch_vars.append(var)

            chk = ttk.Checkbutton(
                chip,
                text=self._channel_names[idx],
                variable=var,
                style=f"Ch{idx}.TCheckbutton",
                command=lambda i=idx: self._on_channel_toggle(i),
            )
            chk.pack(side=tk.LEFT)
            self._ch_chk_widgets.append(chk)

            val_lbl = tk.Label(
                chip,
                text="--",
                bg=THEME.bg_input,
                fg=self._channel_text_colors[idx],
                font=FONTS.ui_medium,
                width=9,
                anchor="e",
            )
            val_lbl.pack(side=tk.LEFT, padx=(dp(4), 0))
            self._ch_val_labels.append(val_lbl)

        # 右侧 FPS 与点数状态徽标
        self._fps_lbl = ttk.Label(
            bar,
            text="0.0 FPS · 0 点",
            style="SoftMuted.TLabel",
            font=FONTS.small,
        )
        self._fps_lbl.pack(side=tk.RIGHT, padx=(dp(6), 0))

        # 图例区底部分割发丝线
        self._div_mid = tk.Frame(self._card, bg=THEME.border_faint, height=1)
        self._div_mid.grid(row=3, column=0, sticky="ew")

    def _build_canvas(self) -> None:
        container = tk.Frame(
            self._card,
            bg=THEME.border,
            padx=1,
            pady=1,
        )
        self._canvas_container = container
        container.grid(row=4, column=0, sticky="nsew", padx=dp(10), pady=dp(5))
        container.grid_rowconfigure(0, weight=1, minsize=dp(160))
        container.grid_columnconfigure(0, weight=1)

        self._canvas = tk.Canvas(
            container,
            bg=THEME.bg_plot,
            highlightthickness=0,
            bd=0,
            height=dp(240),
            cursor="crosshair",
            takefocus=True,
        )
        self._canvas.grid(row=0, column=0, sticky="nsew")

        # 画布下方水平历史滚动条 + 一键「回到实时」按钮
        self._hscroll_div = tk.Frame(container, bg=THEME.border_faint, height=1)
        self._hscroll_div.grid(row=1, column=0, sticky="ew")

        self._hscroll_bar = tk.Frame(container, bg=THEME.bg_soft)
        self._hscroll_bar.grid(row=2, column=0, sticky="ew")
        self._hscroll_bar.grid_columnconfigure(0, weight=1)

        self._hscroll = ttk.Scrollbar(
            self._hscroll_bar,
            orient=tk.HORIZONTAL,
            style="Horizontal.TScrollbar",
            command=self._on_hscroll,
        )
        self._hscroll.grid(row=0, column=0, sticky="ew", padx=(dp(2), dp(6)), pady=dp(1))
        self._hscroll.set(0.0, 1.0)

        self._live_btn = ttk.Button(
            self._hscroll_bar,
            text="回到实时",
            style="Tool.TButton",
            command=self.jump_to_live,
            state="disabled",
        )
        self._live_btn.grid(row=0, column=1, sticky="e", padx=(0, dp(4)), pady=dp(1))

        dash_pat = (dp(4), dp(4))
        grid_border_w = max(1, int(round(get_dpi_scale() * 0.75)))

        # 预分配全部静态与动态 Canvas 图元（杜绝每帧 create/delete）
        self._plot_border_id = self._canvas.create_rectangle(
            0, 0, 1, 1,
            outline=THEME.border,
            width=grid_border_w,
        )
        self._hgrid_ids = [
            self._canvas.create_line(0, 0, 1, 0, fill=THEME.grid_major, dash=dash_pat)
            for _ in range(self.Y_GRID_COUNT)
        ]
        self._vgrid_ids = [
            self._canvas.create_line(0, 0, 0, 1, fill=THEME.grid_major, dash=dash_pat)
            for _ in range(self.X_GRID_COUNT)
        ]
        self._ylabel_ids = [
            self._canvas.create_text(
                0, 0,
                text="",
                fill=THEME.text_muted,
                font=FONTS.small,
                anchor="e",
            )
            for _ in range(self.Y_GRID_COUNT)
        ]
        self._xlabel_ids = [
            self._canvas.create_text(
                0, 0,
                text="",
                fill=THEME.text_muted,
                font=FONTS.small,
                anchor="n",
            )
            for _ in range(self.X_GRID_COUNT)
        ]
        self._yunit_id = self._canvas.create_text(
            dp(10), dp(12),
            text="归一化 (%)",
            fill=THEME.text_muted,
            font=FONTS.small,
            anchor="w",
        )
        self._mode_badge_id = self._canvas.create_text(
            dp(100), dp(12),
            text=f"● LIVE · 窗口 {self._window_points} 点",
            fill=THEME.success_text,
            font=FONTS.ui_medium,
            anchor="e",
        )

        # 4 条预分配通道波形折线 + 末端高亮圆点
        self._line_ids = [
            self._canvas.create_line(
                0, 0, 1, 1,
                fill=self._channel_colors[i],
                width=self._line_width,
                capstyle=tk.ROUND,
                joinstyle=tk.ROUND,
                state="hidden",
            )
            for i in range(4)
        ]
        self._dot_ids = [
            self._canvas.create_oval(
                0, 0, 0, 0,
                fill=self._channel_colors[i],
                outline=THEME.dot_outline,
                width=self._dot_outline_w,
                state="hidden",
            )
            for i in range(4)
        ]

        # 鼠标悬停十字标线与暖象牙读数浮窗（预分配，平时隐藏）
        self._crosshair_v = self._canvas.create_line(
            0, 0, 0, 1,
            fill=THEME.border_strong,
            dash=(dp(3), dp(3)),
            state="hidden",
        )
        self._hover_bg = self._canvas.create_rectangle(
            0, 0, 1, 1,
            fill=THEME.bg_card,
            outline=THEME.accent,
            width=max(1, int(round(get_dpi_scale() * 0.75))),
            state="hidden",
        )
        self._hover_text = self._canvas.create_text(
            0, 0,
            text="",
            fill=THEME.text_primary,
            font=FONTS.small,
            anchor="nw",
            state="hidden",
        )

        # 无数据时的引导提示
        self._empty_text_id = self._canvas.create_text(
            dp(200), dp(120),
            text="等待传感器波形数据…\n点击左侧「打开串口」(默认 VIRTUAL-MCU) 或下方「加载回放 CSV」立即体验",
            fill=THEME.text_muted,
            font=FONTS.ui,
            justify=tk.CENTER,
        )

        # 事件绑定：尺寸变化、拖拽左右平移、滚轮缩放/平移、键盘左右微调、鼠标悬停读数
        self._canvas.bind("<Configure>", self._on_canvas_resize)
        self._canvas.bind("<ButtonPress-1>", self._on_canvas_press)
        self._canvas.bind("<B1-Motion>", self._on_canvas_drag)
        self._canvas.bind("<ButtonRelease-1>", self._on_canvas_release)
        self._canvas.bind("<MouseWheel>", self._on_canvas_wheel)
        self._canvas.bind("<Shift-MouseWheel>", self._on_canvas_shift_wheel)
        self._canvas.bind("<Control-MouseWheel>", self._on_canvas_ctrl_wheel)
        self._canvas.bind("<Left>", self._on_canvas_key_left)
        self._canvas.bind("<Right>", self._on_canvas_key_right)
        self._canvas.bind("<Home>", self._on_canvas_key_home)
        self._canvas.bind("<End>", self._on_canvas_key_end)
        self._canvas.bind("<Motion>", self._on_canvas_motion)
        self._canvas.bind("<Leave>", self._on_canvas_leave)

    def _build_playback_bar(self) -> None:
        self._div_bot = tk.Frame(self._card, bg=THEME.border_faint, height=1)
        self._div_bot.grid(row=5, column=0, sticky="ew")

        bar = ttk.Frame(self._card, style="Soft.TFrame", padding=(dp(10), dp(4)))
        bar.grid(row=6, column=0, sticky="ew")
        bar.grid_columnconfigure(5, weight=1)

        self._load_pb_btn = ttk.Button(
            bar,
            text="加载回放 CSV",
            style="Tool.TButton",
            command=self._on_load_playback_click,
        )
        self._load_pb_btn.grid(row=0, column=0, padx=(0, dp(6)))

        self._pb_play_btn = ttk.Button(
            bar,
            text="播放",
            style="Success.TButton",
            command=self._on_playback_play_toggle,
        )
        self._pb_play_btn.grid(row=0, column=1, padx=dp(3))

        self._pb_stop_btn = ttk.Button(
            bar,
            text="退出回放",
            style="Tool.TButton",
            command=self.exit_playback_mode,
        )
        self._pb_stop_btn.grid(row=0, column=2, padx=dp(3))

        ttk.Label(bar, text="倍速:", style="SoftMuted.TLabel").grid(row=0, column=3, padx=(dp(8), dp(3)))
        self._speed_var = tk.StringVar(value="1.0x")
        self._speed_combo = ttk.Combobox(
            bar,
            textvariable=self._speed_var,
            values=list(self.SPEED_CHOICES),
            state="readonly",
            width=5,
            font=FONTS.small,
        )
        self._speed_combo.grid(row=0, column=4, padx=(0, dp(10)))
        self._speed_combo.bind("<<ComboboxSelected>>", self._on_speed_change)

        # 可拖拽回放进度条（范围 0..1000 提供千分之一精细拖拽）
        self._slider_var = tk.DoubleVar(value=0.0)
        self._pb_slider = ttk.Scale(
            bar,
            from_=0.0,
            to=1000.0,
            orient=tk.HORIZONTAL,
            variable=self._slider_var,
            command=self._on_slider_move,
        )
        self._pb_slider.grid(row=0, column=5, sticky="ew", padx=(0, dp(10)))
        self._pb_slider.bind("<ButtonPress-1>", self._on_slider_press)
        self._pb_slider.bind("<ButtonRelease-1>", self._on_slider_release)

        self._pb_time_lbl = ttk.Label(
            bar,
            text="实时采集模式",
            style="SoftMuted.TLabel",
            font=FONTS.small,
            anchor="e",
        )
        self._pb_time_lbl.grid(row=0, column=6, sticky="e")

    # ------------------------------------------------------------------
    # 契约冻结公开 API（见 PROTOCOL_AND_API.md 第 5.7 节）
    # ------------------------------------------------------------------
    def append_sample(self, sample: SensorSample) -> None:
        """追加单条 4 通道传感器采样点（若开启流式落盘录制则同步直写 CSV）。"""
        had_full_window = len(self._live_buffer) >= self._window_points
        self._live_buffer.append(sample)
        is_recording = self._stream_recorder.is_recording
        if is_recording:
            try:
                self._stream_recorder.write_sample(sample)
            except Exception as exc:
                self._handle_disk_record_error(exc)
                is_recording = False
        if not self._playback_mode:
            if self._paused:
                if had_full_window or self._pan_offset > 0:
                    self._pan_offset = min(self._max_pan_offset(), self._pan_offset + 1)
            else:
                if self._pan_offset > 0:
                    self._pan_offset = min(self._max_pan_offset(), self._pan_offset + 1)
                self._dirty = True
        if is_recording and (self._paused or self._playback_mode):
            self._maybe_refresh_recording_ui()

    def append_samples(self, samples: Sequence[SensorSample]) -> None:
        """批量追加多条传感器采样点，适合高速流批处理（同步流式落盘录制）。"""
        if not samples:
            return
        added_count = len(samples)
        had_full_window = len(self._live_buffer) >= self._window_points
        self._live_buffer.extend(samples)
        is_recording = self._stream_recorder.is_recording
        if is_recording:
            try:
                self._stream_recorder.write_samples(samples)
            except Exception as exc:
                self._handle_disk_record_error(exc)
                is_recording = False
        if not self._playback_mode:
            if self._paused:
                if had_full_window or self._pan_offset > 0:
                    self._pan_offset = min(self._max_pan_offset(), self._pan_offset + added_count)
            else:
                if self._pan_offset > 0:
                    self._pan_offset = min(self._max_pan_offset(), self._pan_offset + added_count)
                self._dirty = True
        if is_recording and (self._paused or self._playback_mode):
            self._maybe_refresh_recording_ui()

    def clear(self) -> None:
        """清空实时采集缓冲与当前画面（若处于回放模式则同步退出回放）。"""
        self._live_buffer.clear()
        self._frozen_view.clear()
        self._last_rendered_samples.clear()
        self._pan_offset = 0
        self._was_live_before_pause = True
        self._paused_panned = False
        self._drag_active = False
        self._last_hscroll_range = None
        self._last_live_btn_active = None
        if self._playback_mode:
            self.exit_playback_mode()
        self._dirty = True
        self.render_frame()
        self._notify("已清空波形缓冲区")

    def set_paused(self, paused: bool) -> None:
        """设置暂停/继续状态（暂停时锁定当前屏幕快照，并支持在缓冲区内左右滑动回看）。"""
        paused = bool(paused)
        if self._playback_mode:
            if paused:
                self._playback.pause()
            else:
                self._playback.play()
            self._update_playback_controls()
            return

        if paused and not self._paused:
            self._was_live_before_pause = self._pan_offset == 0
            self._paused_panned = False
            self._frozen_view = self._slice_live_window()
        elif not paused:
            if self._was_live_before_pause and not self._paused_panned:
                self._pan_offset = 0
            else:
                self._pan_offset = self._clamp_pan_offset(self._pan_offset)
            self._paused_panned = False
            self._frozen_view.clear()
        self._paused = paused
        self._pause_btn.configure(text="继续" if paused else "暂停")
        self._dirty = True

    @property
    def pan_offset(self) -> int:
        """当前水平历史回看偏移点数（0 = 贴合最新实时边缘，> 0 = 向左回看的历史点数）。"""
        return self._pan_offset

    def pan_by(self, delta_samples: int) -> int:
        """按相对采样点数左右平移视口（正数向左看更早历史，负数向右回到较新/实时）。"""
        delta = int(delta_samples)
        if self._playback_mode and self._playback.is_loaded:
            target = self._playback.current_index - delta
            actual = self._seek_playback_index(target)
            return max(0, self._playback.total_samples - 1 - actual)
        return self.set_pan_offset(self._pan_offset + delta)

    def set_pan_offset(self, offset: int) -> int:
        """直接设置水平历史回看偏移点数并立即刷新画面，返回限幅后的实际偏移量。"""
        clamped = self._clamp_pan_offset(offset)
        self._pan_offset = clamped
        if self._paused:
            self._paused_panned = True
            self._frozen_view = self._slice_live_window()
        self._dirty = True
        self.render_frame()
        return self._pan_offset

    def jump_to_live(self) -> None:
        """一键跳转回最新实时边缘（重置水平偏移为 0 并立即重绘）。"""
        self._pan_offset = 0
        if self._paused:
            self._paused_panned = False
            self._was_live_before_pause = True
            self._frozen_view = self._slice_live_window()
        self._dirty = True
        self.render_frame()

    def set_channel_visible(self, ch_index: int, visible: bool) -> None:
        """设置指定通道 (0..3) 的显示或隐藏状态。"""
        if not (0 <= ch_index < 4):
            raise IndexError(f"通道索引超出范围 (0..3): {ch_index}")
        visible = bool(visible)
        self._channel_visible[ch_index] = visible
        self._ch_vars[ch_index].set(visible)
        self._dirty = True

    def set_auto_y(self, enabled: bool) -> None:
        """开启或关闭自动纵轴量程适配。"""
        self._auto_y = bool(enabled)
        self._auto_y_var.set(self._auto_y)
        self._sync_y_entries_state()
        self._dirty = True

    def set_normalized(self, enabled: bool) -> None:
        """开启或关闭 0-100% 独立通道归一化视图。"""
        self._normalized = bool(enabled)
        self._norm_var.set(self._normalized)
        self._sync_y_entries_state()
        self._dirty = True

    def set_y_range(self, y_min: float, y_max: float) -> None:
        """设置手动 Y 轴上下限，并自动切换到手动物理量坐标模式。"""
        y_min_f = float(y_min)
        y_max_f = float(y_max)
        if not (math.isfinite(y_min_f) and math.isfinite(y_max_f)):
            raise ValueError("Y 轴范围必须为有限数值")
        if y_max_f <= y_min_f:
            raise ValueError("Y 轴上限必须大于下限")
        self._y_min = y_min_f
        self._y_max = y_max_f
        self._auto_y = False
        self._normalized = False
        self._auto_y_var.set(False)
        self._norm_var.set(False)
        self._ymin_var.set(f"{y_min_f:g}")
        self._ymax_var.set(f"{y_max_f:g}")
        self._sync_y_entries_state()
        self._dirty = True

    def render_frame(self) -> None:
        """立即执行一帧 Canvas 增量重绘（供 MainWindow 限频调用及 auto_test 实测渲染 FPS）。"""
        w = self._canvas.winfo_width()
        h = self._canvas.winfo_height()
        # 在无头自动化测试或窗口尚未映射时使用合理虚拟尺寸，保证坐标计算与基准测试稳定
        if w < dp(120):
            w = dp(800)
        if h < dp(100):
            h = dp(300)

        if (w, h) != self._last_canvas_size:
            self._layout_static_grid(w, h)
            self._last_canvas_size = (w, h)

        samples = self._get_active_window_samples()
        self._last_rendered_samples = samples

        left = self._pad_left
        right = max(left + 10, w - self._pad_right)
        top = self._pad_top
        bottom = max(top + 10, h - self._pad_bottom)
        plot_w = right - left
        plot_h = bottom - top

        # 更新左上角单位提示与右上角模式徽标
        if self._normalized:
            self._canvas.itemconfigure(self._yunit_id, text="归一化 (%)")
        else:
            mode_tag = "自动Y" if self._auto_y else "手动Y"
            self._canvas.itemconfigure(self._yunit_id, text=f"物理值 ({mode_tag})")

        self._update_mode_badge()
        self._update_hscroll()
        self._update_live_btn_state()

        n = len(samples)
        if n == 0:
            self._canvas.itemconfigure(self._empty_text_id, state="normal")
            for ch in range(4):
                self._canvas.itemconfigure(self._line_ids[ch], state="hidden")
                self._canvas.itemconfigure(self._dot_ids[ch], state="hidden")
                self._ch_val_labels[ch].configure(text="--")
            self._update_y_ticks(0.0, 100.0 if self._normalized else self._y_max, self._normalized)
            self._update_x_ticks([])
        else:
            self._canvas.itemconfigure(self._empty_text_id, state="hidden")
            y_lo, y_hi, ch_bounds = self._compute_y_bounds(samples)
            self._update_y_ticks(y_lo, y_hi, self._normalized)
            self._update_x_ticks(samples)

            x_inset = dp_f(5.0)
            draw_left = left + x_inset
            draw_w = max(10.0, plot_w - 2.0 * x_inset)
            x_denom = max(1, n - 1)
            x_step = draw_w / x_denom
            latest_vals = samples[-1].channels
            r = self._dot_radius

            for ch in range(4):
                u = self._channel_units[ch]
                val_txt = _format_num(latest_vals[ch]) + (f" {u}" if u else "")
                self._ch_val_labels[ch].configure(text=val_txt)

                if not self._channel_visible[ch]:
                    self._canvas.itemconfigure(self._line_ids[ch], state="hidden")
                    self._canvas.itemconfigure(self._dot_ids[ch], state="hidden")
                    continue

                if self._normalized:
                    c_lo, c_hi = ch_bounds[ch]
                else:
                    c_lo, c_hi = y_lo, y_hi
                span = c_hi - c_lo
                if span <= 1e-12:
                    span = 1.0
                inv_span = plot_h / span

                coords: List[float] = []
                last_x = float(draw_left)
                last_y = float(bottom)
                for i, smp in enumerate(samples):
                    v = smp.channels[ch]
                    if not math.isfinite(v):
                        continue
                    px = draw_left + (i * x_step if n > 1 else draw_w * 0.5)
                    py = bottom - (v - c_lo) * inv_span
                    if py < top + 2:
                        py = top + 2
                    elif py > bottom - 2:
                        py = bottom - 2
                    coords.append(px)
                    coords.append(py)
                    last_x = px
                    last_y = py

                if len(coords) >= 4:
                    self._canvas.coords(self._line_ids[ch], *coords)
                    self._canvas.itemconfigure(self._line_ids[ch], state="normal")
                else:
                    self._canvas.itemconfigure(self._line_ids[ch], state="hidden")

                if len(coords) >= 2:
                    self._canvas.coords(
                        self._dot_ids[ch],
                        last_x - r, last_y - r, last_x + r, last_y + r,
                    )
                    self._canvas.itemconfigure(self._dot_ids[ch], state="normal")
                else:
                    self._canvas.itemconfigure(self._dot_ids[ch], state="hidden")

        self._dirty = False

        # 计算平滑 FPS（精确支持正常 GUI 30FPS 与 auto_test 高频压测）
        now = time.perf_counter()
        self._render_times.append(now)
        if len(self._render_times) >= 2:
            dt_span = self._render_times[-1] - self._render_times[0]
            if dt_span > 1e-6:
                self._fps = (len(self._render_times) - 1) / dt_span
        if now - self._last_fps_ui_t >= 0.25 or n == 0:
            self._last_fps_ui_t = now
            self._update_status_badge()

    def export_png(self, path: str | Path, width: int = 1280, height: int = 640) -> Path:
        """使用 Pillow 按 Anthropic 暖象牙风格离屏高清绘制当前波形并保存为 PNG（100% 无衬线字体）。"""
        if not HAS_PILLOW or Image is None or ImageDraw is None or ImageFont is None:
            raise RuntimeError(
                "当前 Python 环境未安装 Pillow 库，无法导出 PNG 波形截图。请运行 pip install Pillow 后重试。"
            )
        out_path = Path(path)
        out_path.parent.mkdir(parents=True, exist_ok=True)

        width = max(640, int(width))
        height = max(360, int(height))

        img = Image.new("RGB", (width, height), THEME.bg_card)
        draw = ImageDraw.Draw(img)

        # 100% Anthropic 无衬线字体（Noto Sans SC Medium + Noto Sans SC + Poppins Medium）
        med_path = find_medium_font_path()
        reg_path = find_chinese_font_path()
        lat_path = find_latin_medium_font_path()
        font_title = self._load_pil_font(med_path or reg_path, 20)
        font_badge = self._load_pil_font(lat_path or med_path, 12)
        font_legend_name = self._load_pil_font(med_path or reg_path, 13)
        font_legend_val = self._load_pil_font(med_path or reg_path, 13)
        font_legend_range = self._load_pil_font(reg_path or med_path, 11)
        font_axis = self._load_pil_font(reg_path or med_path, 12)
        font_sub = self._load_pil_font(reg_path or med_path, 12)

        # 顶部暖象牙编辑标题栏
        header_h = 58
        legend_h = 62
        footer_h = 34

        draw.rectangle([0, 0, width, header_h], fill=THEME.bg_root)
        # 左侧陶土强调条
        draw.rectangle([0, 0, 5, header_h], fill=THEME.accent)
        draw.line([0, header_h, width, header_h], fill=THEME.border, width=1)

        # 产品编号陶土胶囊徽章
        badge_txt = "L1-PC-024"
        bb_b = draw.textbbox((0, 0), badge_txt, font=font_badge)
        bw = (bb_b[2] - bb_b[0]) + 18
        bh = 24
        bx = 22
        by = (header_h - bh) // 2
        draw.rounded_rectangle([bx, by, bx + bw, by + bh], radius=6, fill=THEME.accent)
        draw.text((bx + 9, by + (bh - (bb_b[3] - bb_b[1])) // 2 - bb_b[1]), badge_txt, fill=THEME.accent_fg, font=font_badge)

        if self._playback_mode:
            mode_str = "波形回放"
        elif self._paused:
            mode_str = f"实时暂停 (回看 -{self._pan_offset}点)" if self._pan_offset > 0 else "实时暂停"
        elif self._pan_offset > 0:
            mode_str = f"历史回看 (-{self._pan_offset}点)"
        else:
            mode_str = "实时监测"
        scale_str = (
            "归一化 0–100%"
            if self._normalized
            else ("自动量程" if self._auto_y else f"手动量程 [{self._y_min:g}, {self._y_max:g}]")
        )
        title_text = f"四通道传感器波形快照  ·  {mode_str} ({scale_str})"
        bb_t = draw.textbbox((0, 0), title_text, font=font_title)
        ty = (header_h - (bb_t[3] - bb_t[1])) // 2 - bb_t[1]
        draw.text((bx + bw + 14, ty), title_text, fill=THEME.text_primary, font=font_title)

        ts_text = format_timestamp_ms(time.time(), with_date=True)
        ts_box = draw.textbbox((0, 0), ts_text, font=font_axis)
        ts_y = (header_h - (ts_box[3] - ts_box[1])) // 2 - ts_box[1]
        draw.text((width - 24 - (ts_box[2] - ts_box[0]), ts_y), ts_text, fill=THEME.text_muted, font=font_axis)

        samples = self._get_active_window_samples()
        y_lo, y_hi, ch_bounds = self._compute_y_bounds(samples) if samples else (0.0, 100.0, [(0.0, 1.0)] * 4)

        # 图例条：4 张纯白圆角小卡片 + 左侧通道色条
        legend_top = header_h + 10
        legend_card_h = 46
        gap = 12
        margin_x = 22
        card_w = (width - margin_x * 2 - gap * 3) // 4

        for ch in range(4):
            cx = margin_x + ch * (card_w + gap)
            vis = self._channel_visible[ch]
            swatch_col = self._channel_colors[ch] if vis else THEME.led_off
            val_col = self._channel_text_colors[ch] if vis else THEME.text_muted

            draw.rounded_rectangle(
                [cx, legend_top, cx + card_w, legend_top + legend_card_h],
                radius=8,
                fill=THEME.bg_input,
                outline=THEME.border,
                width=1,
            )
            draw.rounded_rectangle(
                [cx + 6, legend_top + 7, cx + 10, legend_top + legend_card_h - 7],
                radius=2,
                fill=swatch_col,
            )

            name = self._channel_names[ch]
            unit = self._channel_units[ch]
            draw.text((cx + 18, legend_top + 6), name, fill=THEME.text_primary if vis else THEME.text_muted, font=font_legend_name)

            if samples and vis:
                latest = samples[-1].channels[ch]
                c_lo, c_hi = ch_bounds[ch]
                latest_txt = f"{_format_num(latest)}{unit}"
                range_txt = f"区间 {_format_num(c_lo)} ~ {_format_num(c_hi)} {unit}".strip()
            elif not vis:
                latest_txt = "已隐藏"
                range_txt = "通道已关闭显示"
            else:
                latest_txt = "--"
                range_txt = "等待数据采样"

            v_bb = draw.textbbox((0, 0), latest_txt, font=font_legend_val)
            draw.text((cx + card_w - 10 - (v_bb[2] - v_bb[0]), legend_top + 6), latest_txt, fill=val_col, font=font_legend_val)
            draw.text((cx + 18, legend_top + 26), range_txt, fill=THEME.text_muted, font=font_legend_range)

        # 纯白绘图区
        p_left = 86
        p_right = width - 26
        p_top = header_h + legend_h + 6
        p_bottom = height - footer_h - 30
        p_w = max(10, p_right - p_left)
        p_h = max(10, p_bottom - p_top)

        draw.rounded_rectangle(
            [p_left, p_top, p_right, p_bottom],
            radius=6,
            fill=THEME.bg_plot,
            outline=THEME.border,
            width=1,
        )

        # 绘制水平网格线与 Y 刻度
        for i in range(self.Y_GRID_COUNT):
            frac = i / (self.Y_GRID_COUNT - 1)
            gy = int(round(p_top + frac * p_h))
            if 0 < i < self.Y_GRID_COUNT - 1:
                self._draw_dashed_line(draw, p_left + 1, gy, p_right - 1, gy, THEME.grid_major)
            tick_val = (100.0 * (1.0 - frac)) if self._normalized else (y_hi - frac * (y_hi - y_lo))
            lbl = _format_axis_tick(tick_val, self._normalized)
            bb = draw.textbbox((0, 0), lbl, font=font_axis)
            tw, th = bb[2] - bb[0], bb[3] - bb[1]
            draw.text((p_left - 12 - tw, gy - th // 2 - bb[1]), lbl, fill=THEME.text_muted, font=font_axis)

        # 绘制垂直网格线与 X 刻度
        n = len(samples)
        use_elapsed = self._playback_mode or (n > 0 and samples[-1].elapsed_s > 0.0)
        for i in range(self.X_GRID_COUNT):
            frac = i / (self.X_GRID_COUNT - 1)
            gx = int(round(p_left + frac * p_w))
            if 0 < i < self.X_GRID_COUNT - 1:
                self._draw_dashed_line(draw, gx, p_top + 1, gx, p_bottom - 1, THEME.grid_major)
            if n > 0:
                idx = min(n - 1, int(round(frac * (n - 1))))
                xlbl = self._format_sample_x_label(samples[idx], idx, use_elapsed=use_elapsed)
                bb = draw.textbbox((0, 0), xlbl, font=font_axis)
                tw = bb[2] - bb[0]
                draw.text((gx - tw // 2, p_bottom + 8), xlbl, fill=THEME.text_muted, font=font_axis)

        # 绘制 4 通道波形折线
        if n == 0:
            empty_msg = "当前窗口暂无波形数据"
            bb = draw.textbbox((0, 0), empty_msg, font=font_title)
            tw, th = bb[2] - bb[0], bb[3] - bb[1]
            draw.text(
                (p_left + (p_w - tw) // 2, p_top + (p_h - th) // 2),
                empty_msg,
                fill=THEME.text_muted,
                font=font_title,
            )
        else:
            x_inset = 7.0
            draw_left = p_left + x_inset
            draw_w = max(10.0, p_w - 2.0 * x_inset)
            x_step = draw_w / max(1, n - 1)
            for ch in range(4):
                if not self._channel_visible[ch]:
                    continue
                c_lo, c_hi = ch_bounds[ch] if self._normalized else (y_lo, y_hi)
                span = c_hi - c_lo
                if span <= 1e-12:
                    span = 1.0
                pts: List[Tuple[float, float]] = []
                for idx, smp in enumerate(samples):
                    v = smp.channels[ch]
                    if not math.isfinite(v):
                        continue
                    px = draw_left + (idx * x_step if n > 1 else draw_w * 0.5)
                    py = p_bottom - ((v - c_lo) / span) * p_h
                    py = max(p_top + 4, min(p_bottom - 4, py))
                    pts.append((px, py))
                if len(pts) >= 2:
                    draw.line(pts, fill=self._channel_colors[ch], width=3, joint="curve")
                if pts:
                    ex, ey = pts[-1]
                    r = 5
                    draw.ellipse(
                        [ex - r, ey - r, ex + r, ey + r],
                        fill=self._channel_colors[ch],
                        outline=THEME.dot_outline,
                        width=2,
                    )

        # 底部细发丝边与注脚信息
        draw.line([0, height - footer_h, width, height - footer_h], fill=THEME.border_faint, width=1)
        total_pts = self._playback.total_samples if self._playback_mode else len(self._live_buffer)
        footer_txt = f"窗口显示: {n} 点  ·  缓存总计: {total_pts} 点  ·  Pillow 离屏高清渲染"
        fb = draw.textbbox((0, 0), footer_txt, font=font_sub)
        fy = height - footer_h + (footer_h - (fb[3] - fb[1])) // 2 - fb[1]
        draw.text((22, fy), footer_txt, fill=THEME.text_muted, font=font_sub)

        right_note = "Clay · Sky · Olive · Fig"
        rb = draw.textbbox((0, 0), right_note, font=font_badge)
        ry = height - footer_h + (footer_h - (rb[3] - rb[1])) // 2 - rb[1]
        draw.text((width - 24 - (rb[2] - rb[0]), ry), right_note, fill=THEME.text_muted, font=font_badge)

        # 外框细发丝描边
        draw.rectangle([0, 0, width - 1, height - 1], outline=THEME.border, width=1)

        img.save(out_path, format="PNG")
        return out_path

    def refresh_theme(self) -> None:
        """深浅色主题热切换时原位刷新示波器卡片、图例芯片、Canvas 画布背景、网格、曲线与十字浮窗颜色。"""
        if self._use_theme_channel_colors:
            self._channel_colors = THEME.channel_colors
            self._channel_text_colors = THEME.channel_text_colors

        self._ensure_channel_check_styles()
        self._card.configure(
            bg=THEME.bg_card,
            highlightbackground=THEME.border,
            highlightcolor=THEME.border,
        )
        self._title_dot.configure(bg=THEME.bg_card)
        self._div_top.configure(bg=THEME.border_faint)
        self._div_mid.configure(bg=THEME.border_faint)
        self._div_bot.configure(bg=THEME.border_faint)

        for idx in range(4):
            self._ch_chips[idx].configure(bg=THEME.bg_input, highlightbackground=THEME.border)
            self._ch_swatches[idx].configure(bg=self._channel_colors[idx])
            self._ch_val_labels[idx].configure(bg=THEME.bg_input, fg=self._channel_text_colors[idx])

        self._canvas_container.configure(bg=THEME.border)
        self._canvas.configure(bg=THEME.bg_plot)
        self._hscroll_div.configure(bg=THEME.border_faint)
        self._hscroll_bar.configure(bg=THEME.bg_soft)
        self._last_live_btn_active = None
        self._canvas.itemconfigure(self._plot_border_id, outline=THEME.border)

        for gid in self._hgrid_ids:
            self._canvas.itemconfigure(gid, fill=THEME.grid_major)
        for gid in self._vgrid_ids:
            self._canvas.itemconfigure(gid, fill=THEME.grid_major)
        for lid in self._ylabel_ids:
            self._canvas.itemconfigure(lid, fill=THEME.text_muted)
        for lid in self._xlabel_ids:
            self._canvas.itemconfigure(lid, fill=THEME.text_muted)

        self._canvas.itemconfigure(self._yunit_id, fill=THEME.text_muted)
        self._canvas.itemconfigure(self._empty_text_id, fill=THEME.text_muted)

        for idx in range(4):
            self._canvas.itemconfigure(self._line_ids[idx], fill=self._channel_colors[idx])
            self._canvas.itemconfigure(
                self._dot_ids[idx],
                fill=self._channel_colors[idx],
                outline=THEME.dot_outline,
            )

        self._canvas.itemconfigure(self._crosshair_v, fill=THEME.border_strong)
        self._canvas.itemconfigure(self._hover_bg, fill=THEME.bg_card, outline=THEME.accent)
        self._canvas.itemconfigure(self._hover_text, fill=THEME.text_primary)

        self._update_playback_controls()
        self._sync_record_ui()
        self._dirty = True
        self.render_frame()

    def get_recorded_samples(self) -> List[SensorSample]:
        """返回当前实时缓冲区内的全部传感器采样点副本（用于保存 CSV 或测试检查）。"""
        return list(self._live_buffer)

    def get_active_export_samples(
        self,
    ) -> Tuple[List[SensorSample], Tuple[str, str, str, str], bool]:
        """返回当前活动视图可导出的全量波形采样点、4 通道名称元组与是否处于回放模式。"""
        if self._playback_mode and self._playback.is_loaded:
            if hasattr(self._playback, "get_all_samples"):
                pb_samples = self._playback.get_all_samples()
            else:
                pb_samples = list(getattr(self._playback, "_samples", []))
            return pb_samples, self._channel_names, True
        return list(self._live_buffer), self._default_channel_names, False

    def start_disk_recording(self, path: str | Path) -> Path:
        """开启流式波形落盘录制，将新到达采样点实时写入 CSV（绕过 10,000 点内存环形上限）。"""
        saved_path = self._stream_recorder.start(path, self._default_channel_names)
        self._last_rec_ui_t = 0.0
        self._last_rec_ui_count = 0
        self._sync_record_ui()
        self._dirty = True
        self.render_frame()
        self._notify(f"已开启流式波形录制 → {saved_path.name}")
        return saved_path

    def stop_disk_recording(self) -> Tuple[Optional[Path], int]:
        """停止流式波形落盘录制并刷新关闭 CSV 文件，返回 (文件路径, 写入样本数)。"""
        saved_path, count = self._stream_recorder.stop()
        self._sync_record_ui()
        self._dirty = True
        try:
            if self.winfo_exists():
                self.render_frame()
        except tk.TclError:
            pass
        if saved_path is not None:
            self._notify(f"流式波形录制已停止，共写入 {count} 条样本 → {saved_path.name}")
        return saved_path, count

    @property
    def is_disk_recording(self) -> bool:
        """当前是否正在进行流式波形落盘 CSV 录制。"""
        return self._stream_recorder.is_recording

    @property
    def disk_record_count(self) -> int:
        """当前/最近一次流式落盘录制已写入磁盘的采样点总数。"""
        return self._stream_recorder.record_count

    def load_playback_file(self, path: str | Path) -> None:
        """加载保存的波形 CSV 文件并进入回放模式。"""
        total, duration, ch_names = self._playback.load(path)
        if total <= 0:
            self._playback.stop()
            self._playback_mode = False
            self._playback_window.clear()
            self._channel_names = self._default_channel_names
            for idx in range(4):
                self._ch_chk_widgets[idx].configure(text=self._channel_names[idx])
            self._update_playback_controls()
            self._dirty = True
            self.render_frame()
            raise ValueError(
                f"文件 {Path(path).name} 未包含有效的 4 通道数值波形样本（请勿将普通串口日志 CSV 当作波形文件加载）。"
            )

        self._playback_mode = True
        self._last_hscroll_range = None
        self._last_live_btn_active = None
        self._channel_names = tuple(ch_names)  # type: ignore[assignment]
        for idx in range(4):
            self._ch_chk_widgets[idx].configure(text=self._channel_names[idx])

        self._playback_window = self._playback.get_window_at_current(max_points=self._window_points)
        self._update_playback_controls()
        self._dirty = True
        self.render_frame()
        self._notify(f"已加载波形回放文件: {Path(path).name} ({total} 点, {duration:.2f}s)")

    def exit_playback_mode(self) -> None:
        """退出波形回放模式并恢复实时波形监测。"""
        if not self._playback_mode:
            return
        self._playback.stop()
        self._playback_mode = False
        self._playback_window.clear()
        self._last_hscroll_range = None
        self._last_live_btn_active = None
        self._channel_names = self._default_channel_names
        for idx in range(4):
            self._ch_chk_widgets[idx].configure(text=self._channel_names[idx])
        self._update_playback_controls()
        self._dirty = True
        self.render_frame()
        self._notify("已退出波形回放，恢复实时采集视图")

    def tick_playback(self, dt_s: float) -> None:
        """按经过时间 dt_s 推进回放时钟（由 MainWindow 的 after() 循环驱动）。"""
        if not self._playback_mode or not self._playback.is_loaded:
            return
        if not self._playback.is_playing or self._slider_dragging or self._drag_active:
            return

        was_playing = self._playback.is_playing
        new_samples = self._playback.advance(max(0.0, float(dt_s)))
        if new_samples or (was_playing and not self._playback.is_playing):
            self._playback_window = self._playback.get_window_at_current(max_points=self._window_points)
            self._sync_slider_from_playback()
            self._update_playback_controls()
            self._dirty = True

    @staticmethod
    def _fps_label(fps: int) -> str:
        """将内部帧率档位映射为界面显示名称（60 档因实测只能跑到约 50 FPS，故界面显示为 50 FPS）。"""
        return "50 FPS" if int(fps) == 60 else f"{int(fps)} FPS"

    def get_target_fps(self) -> int:
        """返回当前选中的示波器目标刷新帧率 (60 或 30)。"""
        return self._target_fps

    def set_target_fps(self, fps: int) -> None:
        """设置示波器目标刷新帧率 (60 或 30)，同步工具栏下拉框并通知主窗口更新限频节拍。"""
        fps_val = int(fps)
        if fps_val not in self.FPS_CHOICES:
            raise ValueError(f"不支持的目标帧率: {fps!r}（可选: {self.FPS_CHOICES}）")
        changed = fps_val != self._target_fps
        self._target_fps = fps_val
        label = self._fps_label(fps_val)
        if self._fps_target_var.get() != label:
            self._fps_target_var.set(label)
        if changed:
            self._render_times.clear()
            self._dirty = True
            if self._on_fps_target_change is not None:
                self._on_fps_target_change(fps_val)

    @property
    def is_playback_mode(self) -> bool:
        """当前是否处于历史 CSV 波形回放模式。"""
        return self._playback_mode

    @property
    def current_fps(self) -> float:
        """最近渲染窗口实测帧率 (FPS)。"""
        return self._fps

    @property
    def is_dirty(self) -> bool:
        """是否存在尚未绘制到屏幕的新数据或视图变更（供 MainWindow 限频调度）。"""
        return self._dirty

    # ------------------------------------------------------------------
    # 内部坐标映射与绘制辅助函数
    # ------------------------------------------------------------------
    def _max_pan_offset(self) -> int:
        return max(0, len(self._live_buffer) - self._window_points)

    def _clamp_pan_offset(self, offset: int) -> int:
        return max(0, min(self._max_pan_offset(), int(offset)))

    def _slice_live_window(self) -> List[SensorSample]:
        buf = self._live_buffer
        total = len(buf)
        if total <= self._window_points:
            self._pan_offset = 0
            return list(buf)
        clamped = self._clamp_pan_offset(self._pan_offset)
        if clamped != self._pan_offset:
            self._pan_offset = clamped
        end = total - clamped
        start = max(0, end - self._window_points)
        return [buf[i] for i in range(start, end)]

    def _update_hscroll(self) -> None:
        if self._playback_mode:
            total = self._playback.total_samples
            win = self._window_points
            if not self._playback.is_loaded or total <= win:
                rng = (0.0, 1.0)
            else:
                end = min(total, self._playback.current_index + 1)
                if end <= win:
                    rng = (0.0, min(1.0, win / total))
                else:
                    start = end - win
                    rng = (start / total, end / total)
        else:
            total = len(self._live_buffer)
            win = self._window_points
            if total <= win:
                rng = (0.0, 1.0)
            else:
                clamped = self._clamp_pan_offset(self._pan_offset)
                end = total - clamped
                start = max(0, end - win)
                rng = (start / total, end / total)

        if rng != self._last_hscroll_range:
            self._last_hscroll_range = rng
            self._hscroll.set(rng[0], rng[1])

    def _update_live_btn_state(self) -> None:
        active = (not self._playback_mode) and (self._pan_offset > 0)
        if active != self._last_live_btn_active:
            self._last_live_btn_active = active
            if active:
                self._live_btn.configure(state="normal", style="Primary.TButton")
            else:
                self._live_btn.configure(state="disabled", style="Tool.TButton")

    def _seek_playback_index(self, target_index: int) -> int:
        if not self._playback_mode or not self._playback.is_loaded:
            return 0
        actual = self._playback.seek_index(target_index)
        self._playback_window = self._playback.get_window_at_current(max_points=self._window_points)
        self._sync_slider_from_playback()
        self._update_playback_time_label()
        self._dirty = True
        self.render_frame()
        return actual

    def _get_active_window_samples(self) -> List[SensorSample]:
        if self._playback_mode:
            return self._playback_window
        if self._paused:
            return self._frozen_view
        return self._slice_live_window()

    def _compute_y_bounds(
        self,
        samples: Sequence[SensorSample],
    ) -> Tuple[float, float, List[Tuple[float, float]]]:
        """计算物理模式全局 Y 范围以及归一化模式各通道独立 Y 范围。"""
        ch_bounds: List[Tuple[float, float]] = []
        global_min = math.inf
        global_max = -math.inf

        for ch in range(4):
            c_min = math.inf
            c_max = -math.inf
            for smp in samples:
                v = smp.channels[ch]
                if not math.isfinite(v):
                    continue
                if v < c_min:
                    c_min = v
                if v > c_max:
                    c_max = v

            if not math.isfinite(c_min) or not math.isfinite(c_max):
                c_min, c_max = 0.0, 1.0
            elif c_max - c_min < 1e-6:
                pad = max(1.0, abs(c_min) * 0.1)
                c_min -= pad
                c_max += pad
            else:
                margin = (c_max - c_min) * 0.08
                c_min -= margin
                c_max += margin

            ch_bounds.append((c_min, c_max))
            if self._channel_visible[ch]:
                if c_min < global_min:
                    global_min = c_min
                if c_max > global_max:
                    global_max = c_max

        if self._normalized:
            return 0.0, 100.0, ch_bounds

        if self._auto_y:
            if not math.isfinite(global_min) or not math.isfinite(global_max):
                return self._y_min, self._y_max, ch_bounds
            if global_max - global_min < 1e-6:
                pad = max(1.0, abs(global_min) * 0.1)
                return global_min - pad, global_max + pad, ch_bounds
            return global_min, global_max, ch_bounds

        return self._y_min, self._y_max, ch_bounds

    def _layout_static_grid(self, w: int, h: int) -> None:
        left = self._pad_left
        right = max(left + 10, w - self._pad_right)
        top = self._pad_top
        bottom = max(top + 10, h - self._pad_bottom)
        plot_w = right - left
        plot_h = bottom - top

        self._canvas.coords(self._plot_border_id, left, top, right, bottom)
        header_y = top * 0.48
        self._canvas.coords(self._yunit_id, left, header_y)
        self._canvas.coords(self._mode_badge_id, right, header_y)
        self._canvas.coords(self._empty_text_id, left + plot_w * 0.5, top + plot_h * 0.5)

        y_lbl_gap = dp(8)
        x_lbl_gap = dp(7)
        for i in range(self.Y_GRID_COUNT):
            frac = i / (self.Y_GRID_COUNT - 1)
            gy = top + frac * plot_h
            self._canvas.coords(self._hgrid_ids[i], left, gy, right, gy)
            self._canvas.coords(self._ylabel_ids[i], left - y_lbl_gap, gy)

        for i in range(self.X_GRID_COUNT):
            frac = i / (self.X_GRID_COUNT - 1)
            gx = left + frac * plot_w
            self._canvas.coords(self._vgrid_ids[i], gx, top, gx, bottom)
            self._canvas.coords(self._xlabel_ids[i], gx, bottom + x_lbl_gap)

    def _update_y_ticks(self, y_lo: float, y_hi: float, normalized: bool) -> None:
        span = y_hi - y_lo
        for i in range(self.Y_GRID_COUNT):
            frac = i / (self.Y_GRID_COUNT - 1)
            val = (100.0 * (1.0 - frac)) if normalized else (y_hi - frac * span)
            self._canvas.itemconfigure(self._ylabel_ids[i], text=_format_axis_tick(val, normalized))

    def _update_x_ticks(self, samples: Sequence[SensorSample]) -> None:
        n = len(samples)
        use_elapsed = self._playback_mode or (n > 0 and samples[-1].elapsed_s > 0.0)
        for i in range(self.X_GRID_COUNT):
            if n == 0:
                txt = ""
            else:
                frac = i / (self.X_GRID_COUNT - 1)
                idx = min(n - 1, int(round(frac * (n - 1))))
                txt = self._format_sample_x_label(samples[idx], idx, use_elapsed=use_elapsed)
            self._canvas.itemconfigure(self._xlabel_ids[i], text=txt)

    def _format_sample_x_label(
        self,
        sample: SensorSample,
        fallback_idx: int,
        *,
        use_elapsed: bool = False,
    ) -> str:
        if use_elapsed or self._playback_mode or sample.elapsed_s > 0.0:
            return f"{sample.elapsed_s:.1f}s"
        if sample.seq is not None:
            return f"#{sample.seq}"
        if sample.timestamp_s > 0:
            return format_timestamp_ms(sample.timestamp_s)[3:11]
        return str(fallback_idx)

    @staticmethod
    def _load_pil_font(font_path: Optional[Path], size: int) -> ImageFont.ImageFont:
        if font_path is not None:
            try:
                return ImageFont.truetype(str(font_path), size=size)
            except Exception:
                pass
        return ImageFont.load_default()

    @staticmethod
    def _draw_dashed_line(
        draw: ImageDraw.ImageDraw,
        x0: int,
        y0: int,
        x1: int,
        y1: int,
        color: str,
        dash: int = 5,
        gap: int = 5,
    ) -> None:
        if y0 == y1:
            x = x0
            while x < x1:
                draw.line([x, y0, min(x + dash, x1), y1], fill=color, width=1)
                x += dash + gap
        else:
            y = y0
            while y < y1:
                draw.line([x0, y, x1, min(y + dash, y1)], fill=color, width=1)
                y += dash + gap

    # ------------------------------------------------------------------
    # 工具栏、鼠标交互与回放条事件处理
    # ------------------------------------------------------------------
    def _toggle_pause(self) -> None:
        if self._playback_mode:
            self._on_playback_play_toggle()
        else:
            self.set_paused(not self._paused)
            self.render_frame()

    def _on_auto_y_toggle(self) -> None:
        enabled = bool(self._auto_y_var.get())
        self._auto_y = enabled
        if enabled and self._normalized:
            self._normalized = False
            self._norm_var.set(False)
        self._sync_y_entries_state()
        self._dirty = True
        self.render_frame()

    def _on_norm_toggle(self) -> None:
        self.set_normalized(bool(self._norm_var.get()))
        self.render_frame()

    def _sync_y_entries_state(self) -> None:
        if self._normalized:
            self._auto_y_chk.configure(state="disabled")
            self._ymin_entry.configure(state="disabled")
            self._ymax_entry.configure(state="disabled")
            self._apply_y_btn.configure(state="disabled")
            return

        self._auto_y_chk.configure(state="normal")
        manual_enabled = not self._auto_y
        state = "normal" if manual_enabled else "disabled"
        self._ymin_entry.configure(state=state)
        self._ymax_entry.configure(state=state)
        self._apply_y_btn.configure(state=state)

    def _apply_manual_y(self) -> None:
        try:
            y_min = float(self._ymin_var.get().strip())
            y_max = float(self._ymax_var.get().strip())
            self.set_y_range(y_min, y_max)
            self.render_frame()
        except ValueError as exc:
            messagebox.showwarning("Y 轴范围无效", f"请输入合法的上下限数值：\n{exc}", parent=self)

    def _on_window_points_change(self, _event: tk.Event) -> None:
        try:
            pts = int(self._win_var.get())
            self._window_points = max(20, pts)
            self._pan_offset = self._clamp_pan_offset(self._pan_offset)
            if self._playback_mode and self._playback.is_loaded:
                self._playback_window = self._playback.get_window_at_current(max_points=self._window_points)
            elif self._paused:
                self._frozen_view = self._slice_live_window()
            self._dirty = True
            self.render_frame()
        except ValueError:
            pass

    def _on_target_fps_selected(self, _event: tk.Event) -> None:
        raw = self._fps_target_var.get().strip().upper().replace("FPS", "").strip()
        try:
            fps_val = int(raw)
        except ValueError:
            self._fps_target_var.set(self._fps_label(self._target_fps))
            return
        if fps_val == 50:
            fps_val = 60
        if fps_val in self.FPS_CHOICES:
            self.set_target_fps(fps_val)
        else:
            self._fps_target_var.set(self._fps_label(self._target_fps))

    def _on_channel_toggle(self, ch_index: int) -> None:
        self._channel_visible[ch_index] = bool(self._ch_vars[ch_index].get())
        self._dirty = True
        self.render_frame()

    def _on_canvas_resize(self, _event: tk.Event) -> None:
        self._dirty = True
        self.render_frame()

    def _on_hscroll(self, *args: str) -> None:
        """处理画布下方水平滚动条的 moveto / scroll 指令。"""
        if not args:
            return
        cmd = args[0]

        if self._playback_mode:
            if not self._playback.is_loaded or self._playback.total_samples <= 1:
                return
            total = self._playback.total_samples
            win = min(self._window_points, total)
            if cmd == "moveto" and len(args) >= 2:
                try:
                    frac = max(0.0, min(1.0, float(args[1])))
                except ValueError:
                    return
                if total > win:
                    max_start = total - win
                    if frac >= (max_start / total) - 1e-6:
                        target_idx = total - 1
                    else:
                        start = max(0, min(max_start, int(round(frac * total))))
                        target_idx = max(0, min(total - 1, start + win - 1))
                else:
                    target_idx = int(round(frac * (total - 1)))
                self._seek_playback_index(target_idx)
            elif cmd == "scroll" and len(args) >= 3:
                try:
                    count = int(args[1])
                except ValueError:
                    return
                what = args[2]
                step = max(1, int(round(self._window_points * (0.8 if what == "pages" else 0.1))))
                self._seek_playback_index(self._playback.current_index + count * step)
            return

        total = len(self._live_buffer)
        max_off = self._max_pan_offset()
        if max_off <= 0 or total <= 0:
            return

        if cmd == "moveto" and len(args) >= 2:
            try:
                frac = max(0.0, min(1.0, float(args[1])))
            except ValueError:
                return
            # 右端贴边直接干净吸附回 LIVE (_pan_offset = 0)
            if frac >= (max_off / total) - 1e-6:
                new_offset = 0
            else:
                start = max(0, min(max_off, int(round(frac * total))))
                new_offset = max_off - start
            self.set_pan_offset(new_offset)
        elif cmd == "scroll" and len(args) >= 3:
            try:
                count = int(args[1])
            except ValueError:
                return
            what = args[2]
            step = max(1, int(round(self._window_points * (0.8 if what == "pages" else 0.1))))
            # count < 0 为点击左箭头/左滑槽（向左看更早历史，pan_offset 增大）
            self.pan_by(-count * step)

    def _on_canvas_press(self, event: tk.Event) -> None:
        """左键按下：聚焦画布并开启水平拖拽平移/回放擦洗。"""
        self._canvas.focus_set()
        self._hide_crosshair()
        self._drag_active = True
        self._drag_start_x = float(getattr(event, "x", 0))
        self._drag_start_pan = self._pan_offset
        self._drag_start_pb_idx = self._playback.current_index
        self._canvas.configure(cursor="sb_h_double_arrow")

    def _on_canvas_drag(self, event: tk.Event) -> None:
        """按住左键左右拖拽：向右拖拉出左侧更早历史，向左拖推进至较新/实时（回放模式同步擦洗进度）。"""
        if not self._drag_active:
            return
        self._hide_crosshair()
        dx = float(getattr(event, "x", 0)) - self._drag_start_x
        w = self._canvas.winfo_width()
        if w < dp(120):
            w = dp(800)
        left = self._pad_left
        right = max(left + 10, w - self._pad_right)
        draw_w = max(10.0, (right - left) - 2.0 * dp_f(5.0))
        span_samples = max(1, self._window_points - 1)
        delta_samples = int(round(dx * span_samples / draw_w))

        if self._playback_mode:
            if not self._playback.is_loaded or self._playback.total_samples <= 1:
                return
            target_idx = max(0, min(self._playback.total_samples - 1, self._drag_start_pb_idx - delta_samples))
            if target_idx != self._playback.current_index:
                self._seek_playback_index(target_idx)
            return

        target_offset = self._clamp_pan_offset(self._drag_start_pan + delta_samples)
        if target_offset != self._pan_offset:
            self.set_pan_offset(target_offset)

    def _on_canvas_release(self, _event: tk.Event) -> None:
        """释放左键：结束拖拽并恢复十字瞄准光标。"""
        self._drag_active = False
        self._canvas.configure(cursor="crosshair")

    def _on_canvas_key_left(self, _event: tk.Event) -> str:
        """方向键 ←：向左回看更早历史（步长约 10% 窗口点数）。"""
        step = max(1, int(round(self._window_points * 0.1)))
        self.pan_by(step)
        return "break"

    def _on_canvas_key_right(self, _event: tk.Event) -> str:
        """方向键 →：向右推进至更新/实时（步长约 10% 窗口点数）。"""
        step = max(1, int(round(self._window_points * 0.1)))
        self.pan_by(-step)
        return "break"

    def _on_canvas_key_home(self, _event: tk.Event) -> str:
        """Home 键：跳转至已缓存最早历史起点。"""
        if self._playback_mode and self._playback.is_loaded:
            self._seek_playback_index(0)
        else:
            self.set_pan_offset(self._max_pan_offset())
        return "break"

    def _on_canvas_key_end(self, _event: tk.Event) -> str:
        """End 键：一键跳回最新 LIVE 实时边缘（回放模式下跳至末尾）。"""
        if self._playback_mode and self._playback.is_loaded:
            self._seek_playback_index(max(0, self._playback.total_samples - 1))
        else:
            self.jump_to_live()
        return "break"

    def _pan_by_wheel(self, delta: int) -> None:
        if delta == 0:
            return
        notches = max(1, abs(int(delta)) // 120) if abs(int(delta)) >= 120 else 1
        step = max(1, int(round(self._window_points * 0.15))) * notches
        self.pan_by(step if delta > 0 else -step)

    def _on_canvas_shift_wheel(self, event: tk.Event) -> str:
        """Shift + 滚轮：左右平滑平移历史波形（每格约 15% 窗口点数）。"""
        self._pan_by_wheel(int(getattr(event, "delta", 0)))
        return "break"

    def _on_canvas_ctrl_wheel(self, event: tk.Event) -> str:
        """Ctrl + 滚轮：切换时间窗口点数（100 / 300 / 600 / 1200）。"""
        delta = int(getattr(event, "delta", 0))
        if delta == 0:
            return "break"
        choices = list(self.WINDOW_CHOICES)
        try:
            cur_idx = choices.index(self._window_points)
        except ValueError:
            cur_idx = 1
        new_idx = max(0, min(len(choices) - 1, cur_idx + (-1 if delta > 0 else 1)))
        if new_idx != cur_idx:
            self._window_points = choices[new_idx]
            self._win_var.set(str(self._window_points))
            self._pan_offset = self._clamp_pan_offset(self._pan_offset)
            if self._playback_mode and self._playback.is_loaded:
                self._playback_window = self._playback.get_window_at_current(max_points=self._window_points)
            elif self._paused:
                self._frozen_view = self._slice_live_window()
            self._dirty = True
            self.render_frame()
        return "break"

    def _on_canvas_wheel(self, event: tk.Event) -> None:
        """滚轮交互：Shift+滚轮始终水平平移；手动Y模式下普通滚轮缩放Y轴；归一化/自动Y模式下普通滚轮水平平移。"""
        delta = int(getattr(event, "delta", 0))
        if delta == 0:
            return
        state = int(getattr(event, "state", 0))
        shift_held = bool(state & 0x0001)
        ctrl_held = bool(state & 0x0004)
        if shift_held:
            self._pan_by_wheel(delta)
            return
        if ctrl_held:
            self._on_canvas_ctrl_wheel(event)
            return

        if not self._normalized and not self._auto_y:
            y_lo, y_hi = self._y_min, self._y_max
            center = 0.5 * (y_lo + y_hi)
            half = max(1e-3, 0.5 * (y_hi - y_lo))
            factor = 0.85 if delta > 0 else 1.18
            new_half = max(1e-3, half * factor)
            new_lo = round(center - new_half, 3)
            new_hi = round(center + new_half, 3)
            if new_hi <= new_lo:
                eps = max(1e-3, abs(center) * 1e-9)
                new_lo = center - eps
                new_hi = center + eps
            if new_hi > new_lo:
                try:
                    self.set_y_range(new_lo, new_hi)
                    self.render_frame()
                except ValueError:
                    pass
            return

        self._pan_by_wheel(delta)

    def _on_canvas_motion(self, event: tk.Event) -> None:
        if self._drag_active:
            self._hide_crosshair()
            return
        samples = self._last_rendered_samples
        if not samples:
            self._hide_crosshair()
            return

        w = self._canvas.winfo_width()
        h = self._canvas.winfo_height()
        left = self._pad_left
        right = w - self._pad_right
        top = self._pad_top
        bottom = h - self._pad_bottom
        if not (left <= event.x <= right and top <= event.y <= bottom):
            self._hide_crosshair()
            return

        n = len(samples)
        x_inset = dp_f(5.0)
        draw_left = left + x_inset
        draw_w = max(10.0, (right - left) - 2.0 * x_inset)
        frac = max(0.0, min(1.0, (event.x - draw_left) / draw_w))
        idx = min(n - 1, max(0, int(round(frac * (n - 1)))))
        smp = samples[idx]
        snap_x = draw_left + (idx / max(1, n - 1)) * draw_w if n > 1 else draw_left + draw_w * 0.5

        use_elapsed = self._playback_mode or (samples[-1].elapsed_s > 0.0)
        lines = [f"点 #{idx + 1}  ({self._format_sample_x_label(smp, idx, use_elapsed=use_elapsed)})"]
        for ch in range(4):
            if self._channel_visible[ch]:
                u = self._channel_units[ch]
                lines.append(f"{self._channel_names[ch]}: {_format_num(smp.channels[ch])}{u}")
        text = "\n".join(lines)

        self._canvas.coords(self._crosshair_v, snap_x, top, snap_x, bottom)
        self._canvas.itemconfigure(self._crosshair_v, state="normal")

        off_x = dp(12)
        off_y = dp(10)
        pad_x = dp(8)
        pad_y = dp(6)

        self._canvas.itemconfigure(self._hover_text, text=text, state="normal")
        self._canvas.coords(self._hover_text, snap_x + off_x, top + off_y)
        bbox = self._canvas.bbox(self._hover_text)
        if bbox:
            tw = bbox[2] - bbox[0]
            th = bbox[3] - bbox[1]
            tx = snap_x + off_x if (snap_x + off_x + pad_x + tw) < right else max(left + pad_x, snap_x - off_x - tw)
            ty = top + off_y
            self._canvas.coords(self._hover_text, tx, ty)
            self._canvas.coords(self._hover_bg, tx - pad_x, ty - pad_y, tx + tw + pad_x, ty + th + pad_y)
            self._canvas.itemconfigure(self._hover_bg, state="normal")

    def _on_canvas_leave(self, _event: tk.Event) -> None:
        self._hide_crosshair()

    def _hide_crosshair(self) -> None:
        self._canvas.itemconfigure(self._crosshair_v, state="hidden")
        self._canvas.itemconfigure(self._hover_bg, state="hidden")
        self._canvas.itemconfigure(self._hover_text, state="hidden")

    # ---- 流式录制 CSV / 保存 CSV / 导出 PNG 弹窗 ----
    def _update_mode_badge(self) -> None:
        """更新画布右上角模式与流式录制状态徽标（暂停与历史回看均保留活动 REC 计数）。"""
        is_rec = self._stream_recorder.is_recording
        rec_cnt = self._stream_recorder.record_count if is_rec else 0
        if self._playback_mode:
            if is_rec:
                badge_txt = f"● 回放模式 {self._playback.speed:g}x · ● REC {rec_cnt:,} 点"
                badge_col = THEME.danger
            else:
                badge_txt = f"● 回放模式 {self._playback.speed:g}x"
                badge_col = THEME.warning
        elif self._pan_offset > 0:
            if is_rec and self._paused:
                badge_txt = f"◀ 历史回看 (-{self._pan_offset} 点) · 已暂停 · ● REC {rec_cnt:,} 点"
                badge_col = THEME.danger
            elif is_rec:
                badge_txt = f"◀ 历史回看 (-{self._pan_offset} 点) · ● REC {rec_cnt:,} 点"
                badge_col = THEME.danger
            elif self._paused:
                badge_txt = f"◀ 历史回看 (-{self._pan_offset} 点) · 已暂停"
                badge_col = THEME.accent
            else:
                badge_txt = f"◀ 历史回看 (-{self._pan_offset} 点)"
                badge_col = THEME.accent
        elif self._paused:
            badge_txt = f"● REC {rec_cnt:,} 点 · 已暂停" if is_rec else "● 已暂停"
            badge_col = THEME.danger if is_rec else THEME.warning
        elif is_rec:
            badge_txt = f"● REC {rec_cnt:,} 点 · 窗口 {self._window_points} 点"
            badge_col = THEME.danger
        else:
            badge_txt = f"● LIVE · 窗口 {self._window_points} 点"
            badge_col = THEME.success_text
        self._canvas.itemconfigure(self._mode_badge_id, text=badge_txt, fill=badge_col)

    def _maybe_refresh_recording_ui(self, *, force: bool = False) -> None:
        """暂停或回放期间节流刷新顶部录制计数与画布 REC 徽标（每 10 点或 0.2s）。"""
        if not self._stream_recorder.is_recording:
            return
        now = time.perf_counter()
        rec_cnt = self._stream_recorder.record_count
        if (
            force
            or (rec_cnt - self._last_rec_ui_count) >= 10
            or (now - self._last_rec_ui_t) >= 0.20
        ):
            self._last_rec_ui_t = now
            self._last_rec_ui_count = rec_cnt
            try:
                if self.winfo_exists():
                    self._update_status_badge()
                    self._update_mode_badge()
                    if self._paused and not self._playback_mode:
                        self._update_hscroll()
                        self._update_live_btn_state()
            except tk.TclError:
                pass

    def _update_status_badge(self) -> None:
        total_pts = self._playback.total_samples if self._playback_mode else len(self._live_buffer)
        if self._stream_recorder.is_recording:
            rec_cnt = self._stream_recorder.record_count
            self._fps_lbl.configure(
                text=f"{self._fps:5.1f} FPS · {total_pts} 点 · ● 录制 {rec_cnt:,}",
                foreground=THEME.danger,
            )
        else:
            self._fps_lbl.configure(
                text=f"{self._fps:5.1f} FPS · {total_pts} 点",
                foreground=THEME.text_muted,
            )

    def _sync_record_ui(self) -> None:
        try:
            if not self.winfo_exists():
                return
            if self._stream_recorder.is_recording:
                self._record_btn.configure(text="■ 停止录制", style="Danger.TButton")
            else:
                self._record_btn.configure(text="● 录制CSV", style="Tool.TButton")
            self._update_status_badge()
        except tk.TclError:
            pass

    def _handle_disk_record_error(self, exc: Exception) -> None:
        try:
            self._stream_recorder.stop()
        except Exception:
            pass
        self._sync_record_ui()
        self._notify(f"流式波形录制写入失败，已自动停止：{exc}")

    def _on_record_csv_toggle(self) -> None:
        if self.is_disk_recording:
            saved_path, count = self.stop_disk_recording()
            if saved_path is not None:
                messagebox.showinfo(
                    "录制完成",
                    f"流式波形录制已停止，共写入 {count} 条采样点到：\n{saved_path}",
                    parent=self,
                )
            return

        default_name = f"waveform_rec_{time.strftime('%Y%m%d_%H%M%S')}.csv"
        path = filedialog.asksaveasfilename(
            parent=self,
            title="选择流式波形录制目标文件 (.csv)",
            defaultextension=".csv",
            initialfile=default_name,
            filetypes=[("CSV 波形数据", "*.csv"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            self.start_disk_recording(path)
        except Exception as exc:
            messagebox.showerror("启动录制失败", f"无法创建流式录制文件：\n{exc}", parent=self)

    def _on_save_csv_click(self) -> None:
        samples, ch_names, is_pb = self.get_active_export_samples()
        if not samples:
            messagebox.showinfo("提示", "当前没有可保存的波形数据。", parent=self)
            return
        default_name = f"waveform_{time.strftime('%Y%m%d_%H%M%S')}.csv"
        path = filedialog.asksaveasfilename(
            parent=self,
            title="保存波形数据 (.csv)",
            defaultextension=".csv",
            initialfile=default_name,
            filetypes=[("CSV 波形数据", "*.csv"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            count = save_waveform_csv(path, samples, ch_names)
            if is_pb:
                self._notify(f"已另存当前回放波形数据 ({count} 点)")
                messagebox.showinfo(
                    "保存成功",
                    f"已另存当前回放波形数据 ({count} 点) 到：\n{path}",
                    parent=self,
                )
            elif count >= self._max_buffer_points:
                self._notify(
                    f"已保存最近 {count} 条内存缓冲波形采样点到 {Path(path).name}（实时内存环上限 {self._max_buffer_points} 点，超长全量记录请使用「● 录制CSV」）"
                )
                messagebox.showinfo(
                    "保存成功",
                    (
                        f"已保存最近 {count} 条内存缓冲波形采样点到：\n{path}\n\n"
                        f"提示：实时内存环上限为 {self._max_buffer_points} 点，如需超长时全量记录请使用工具栏「● 录制CSV」边采边录。"
                    ),
                    parent=self,
                )
            else:
                self._notify(f"已保存 {count} 条波形数据到 {Path(path).name}")
                messagebox.showinfo("保存成功", f"成功导出 {count} 条波形采样点到：\n{path}", parent=self)
        except Exception as exc:
            messagebox.showerror("保存失败", f"保存波形 CSV 失败：\n{exc}", parent=self)

    def _on_export_png_click(self) -> None:
        default_name = f"waveform_{time.strftime('%Y%m%d_%H%M%S')}.png"
        path = filedialog.asksaveasfilename(
            parent=self,
            title="导出高清波形截图 (.png)",
            defaultextension=".png",
            initialfile=default_name,
            filetypes=[("PNG 图片", "*.png"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            saved = self.export_png(path, width=1280, height=640)
            self._notify(f"已导出 PNG 波形截图: {saved.name}")
            messagebox.showinfo("导出成功", f"已使用离屏高清渲染保存 PNG 截图：\n{saved}", parent=self)
        except Exception as exc:
            messagebox.showerror("导出失败", f"导出 PNG 截图失败：\n{exc}", parent=self)

    # ---- 回放控制条事件 ----
    def _on_load_playback_click(self) -> None:
        path = filedialog.askopenfilename(
            parent=self,
            title="选择已保存的波形 CSV 文件进行回放",
            filetypes=[("CSV 波形文件", "*.csv"), ("所有文件", "*.*")],
        )
        if not path:
            return
        try:
            self.load_playback_file(path)
        except Exception as exc:
            messagebox.showerror("加载回放失败", f"无法解析该波形文件：\n{exc}", parent=self)

    def _on_playback_play_toggle(self) -> None:
        if not self._playback_mode or not self._playback.is_loaded:
            return
        if self._playback.is_playing:
            self._playback.pause()
        else:
            if self._playback.total_samples > 0 and self._playback.current_index >= self._playback.total_samples - 1:
                self._playback.seek_index(0)
            self._playback.play()
        self._update_playback_controls()

    def _on_speed_change(self, _event: tk.Event) -> None:
        raw = self._speed_var.get().rstrip("xX")
        try:
            spd = float(raw)
            self._playback.set_speed(spd)
            self._dirty = True
            self.render_frame()
        except ValueError:
            pass

    def _on_slider_press(self, _event: tk.Event) -> None:
        if self._playback_mode and self._playback.is_loaded:
            self._slider_dragging = True

    def _on_slider_release(self, _event: tk.Event) -> None:
        if not self._playback_mode or not self._playback.is_loaded:
            self._slider_dragging = False
            return
        self._slider_dragging = False
        self._apply_slider_seek(float(self._slider_var.get()))

    def _on_slider_move(self, value_str: str) -> None:
        if self._slider_programmatic:
            return
        if not self._playback_mode or not self._playback.is_loaded:
            return
        try:
            self._apply_slider_seek(float(value_str))
        except ValueError:
            pass

    def _apply_slider_seek(self, slider_val: float) -> None:
        ratio = max(0.0, min(1.0, slider_val / 1000.0))
        self._playback.seek_ratio(ratio)
        self._playback_window = self._playback.get_window_at_current(max_points=self._window_points)
        self._update_playback_time_label()
        self._dirty = True
        self.render_frame()

    def _sync_slider_from_playback(self) -> None:
        self._slider_programmatic = True
        try:
            self._slider_var.set(self._playback.progress_ratio * 1000.0)
        finally:
            self._slider_programmatic = False

    def _update_playback_controls(self) -> None:
        if self._playback_mode and self._playback.is_loaded:
            self._title_lbl.configure(text="历史波形回放", foreground=THEME.warning)
            self._title_dot.itemconfigure(self._title_dot_id, fill=THEME.warning_accent)
            self._pb_play_btn.configure(
                state="normal",
                text="暂停" if self._playback.is_playing else "播放",
                style="Warning.TButton" if self._playback.is_playing else "Success.TButton",
            )
            self._pb_stop_btn.configure(state="normal")
            self._speed_combo.configure(state="readonly")
            self._pb_slider.configure(state="normal")
            self._sync_slider_from_playback()
            self._update_playback_time_label()
        else:
            self._title_lbl.configure(text="波形示波器", foreground=THEME.text_primary)
            self._title_dot.itemconfigure(self._title_dot_id, fill=THEME.accent)
            self._pb_play_btn.configure(state="disabled", text="播放", style="Tool.TButton")
            self._pb_stop_btn.configure(state="normal" if self._playback_mode else "disabled")
            self._speed_combo.configure(state="disabled")
            self._pb_slider.configure(state="disabled")
            self._slider_programmatic = True
            try:
                self._slider_var.set(0.0)
            finally:
                self._slider_programmatic = False
            self._pb_time_lbl.configure(text="实时采集模式", foreground=THEME.text_muted)

    def _update_playback_time_label(self) -> None:
        cur_t = self._playback.current_time_s
        tot_t = self._playback.total_duration_s
        cur_i = self._playback.current_index + (1 if self._playback.total_samples > 0 else 0)
        tot_i = self._playback.total_samples
        self._pb_time_lbl.configure(
            text=f"{cur_t:05.2f}s / {tot_t:05.2f}s ({cur_i}/{tot_i})",
            foreground=THEME.warning,
        )

    def _notify(self, msg: str) -> None:
        if self._on_status is not None:
            self._on_status(msg)
