"""主窗体装配、非阻塞事件轮询循环、避坑告警横幅与优雅退出清理（Anthropic 暖象牙风 + 高 DPI 适配）。

本模块是整个上位机界面层的总装配中心，严格遵守 `PROTOCOL_AND_API.md` 冻结契约：
- 仅通过 `SerialManager` 的线程安全方法与 `poll_events()` 事件队列交互，绝不触碰底层串口线程。
- 不直接导入 `sim_and_tests`，而是通过特性检测（鸭子类型）操作活动虚拟传输层，严格维护单向依赖图 (DAG)。
- 在构建任何子控件前先执行 `init_dpi_scaling()` 与 `apply_theme()`，确保 100%~250% Windows 缩放全界面清晰对齐。
- 通过 `root.after(10, ...)` 实现非阻塞批处理轮询、可选 60 FPS（默认）/ 30 FPS 限频示波器重绘与 ~6 Hz 统计刷新，
  彻底杜绝高速串口流导致界面卡死（防坑 3）并规避 Windows 15.625ms 定时器量化拍频。
"""

from __future__ import annotations

import ctypes
import gc
from pathlib import Path
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any, Dict, List, Optional, Tuple

from core.codec import HexValidationError
from core.esp32_support import EspLogDetector, EspResetMode, normalize_esp_reset_mode
from core.models import (
    BaudWarning,
    EventKind,
    FrameType,
    LedAction,
    LogRecord,
    ParsedFrame,
    ProtocolMode,
    SensorSample,
    SerialConfig,
    SerialErrorKind,
    SerialEvent,
    SerialOperationError,
    TextEncoding,
    VIRTUAL_MCU_PORT,
)
from core.serial_manager import SerialManager
from core.settings import (
    AppSettings,
    get_default_settings_path,
    load_settings,
    save_settings,
)
from ui.control_panel import ControlPanel
from ui.device_panel import DevicePanel
from ui.terminal_panel import TerminalPanel
from ui.theme import (
    FONTS,
    METRICS,
    ScrollableSidebar,
    THEME,
    THEME_MODE_DARK,
    THEME_MODE_LIGHT,
    THEME_MODE_SYSTEM,
    apply_theme,
    apply_window_titlebar_theme,
    detect_windows_dark_mode,
    dp,
    init_dpi_scaling,
    refresh_widget_tree_theme,
)
from ui.waveform_canvas import WaveformCanvas


def _esp_reset_worker_entry(
    serial_manager: SerialManager,
    enter_bootloader: bool,
    mode: str,
    result: Dict[str, Any],
    done_event: threading.Event,
) -> None:
    """在后台工作线程执行 ESP 硬件复位时序（零 MainWindow/Tk 引用，绝不触发跨线程 Tk API/GC）。"""
    try:
        if enter_bootloader:
            result["resolved"] = serial_manager.esp_enter_bootloader(mode)
        else:
            result["resolved"] = serial_manager.esp_reset_chip(mode)
    except Exception as exc:
        result["err"] = exc
    finally:
        done_event.set()


class MainWindow:
    """L1-PC-024《串口调试助手上位机》主窗口控制器。"""

    POLL_INTERVAL_MS = 10          # 主线程非阻塞事件拉取基准节拍（规避 Windows 15.625ms 定时器量化拍频）
    HIRES_60FPS_PERIOD_MS = 16.5   # Windows 1ms 高精度时钟下 60 FPS 漂移补偿目标节拍（约 60.6 Hz）
    DEFAULT_TARGET_FPS = 60        # 默认 60 FPS 丝滑示波器刷新模式
    FPS_RENDER_INTERVALS_S: Dict[int, float] = {
        60: 0.014,                 # 60 FPS 丝滑模式（对齐 Windows 15.625ms 滴答，实测 ~50-64 FPS）
        30: 0.028,                 # 30 FPS 省电模式（对齐 2×15.625ms=31.25ms 滴答，实测 ~30-32 FPS）
    }
    RENDER_MIN_INTERVAL_S = FPS_RENDER_INTERVALS_S[DEFAULT_TARGET_FPS]
    STATS_INTERVAL_S = 0.16        # 流量计数 & 数字仪表 ~6 Hz 刷新，数字清晰不闪眼
    TERMINAL_RX_SAMPLE_HZ = 5.0    # 收发数据终端默认显示采样频率：1 秒显示 5 次 (5 Hz)，后台 100% 无损存储
    TERMINAL_RX_INTERVAL_S = 0.20  # 收发数据终端 5 Hz 显示刷新间隔 (200 ms)
    THEME_CHECK_INTERVAL_S = 1.0   # 系统深浅色注册表探测节流周期（1 Hz）
    MAX_POLL_BATCH = 200           # 单次最多拉取事件数，防止积压阻塞主循环
    MAX_RECONNECT_ATTEMPTS = 5     # 物理串口热拔插自动重连最大尝试次数
    RECONNECT_INTERVAL_MS = 2000   # 物理串口热拔插自动重连探测周期 (ms)

    THEME_OPTIONS: Tuple[Tuple[str, str], ...] = (
        ("跟随系统", THEME_MODE_SYSTEM),
        ("浅色模式", THEME_MODE_LIGHT),
        ("深色模式", THEME_MODE_DARK),
    )

    def __init__(
        self,
        root: tk.Tk,
        serial_manager: SerialManager,
        *,
        auto_connect_sim: bool = False,
        theme_mode: Optional[str] = None,
        scale_override: Optional[float] = None,
        settings_path: Optional[str | Path] = None,
        enable_persistence: bool = True,
    ) -> None:
        self.root = root
        self.serial_manager = serial_manager
        self._closing: bool = False
        self._poll_after_id: Optional[str] = None
        self._sash_after_id: Optional[str] = None
        self._quick_sim_after_id: Optional[str] = None

        # 会话持久化配置加载（自动化测试可传 enable_persistence=False 或临时 settings_path）
        self._enable_persistence: bool = bool(enable_persistence)
        self._settings_path: Path = (
            Path(settings_path) if settings_path is not None else get_default_settings_path()
        )
        loaded_settings: Optional[AppSettings] = (
            load_settings(self._settings_path) if self._enable_persistence else None
        )

        # 主题模式状态（优先显式入参覆盖，其次恢复持久化配置，默认跟随 Windows 系统深色/浅色设置）
        self._theme_label_to_mode: Dict[str, str] = {lbl: m for lbl, m in self.THEME_OPTIONS}
        self._theme_mode_to_label: Dict[str, str] = {m: lbl for lbl, m in self.THEME_OPTIONS}
        if theme_mode is not None and theme_mode in self._theme_mode_to_label:
            self._theme_mode = theme_mode
        elif (
            loaded_settings is not None
            and loaded_settings.theme_mode in self._theme_mode_to_label
        ):
            self._theme_mode = loaded_settings.theme_mode
        else:
            self._theme_mode = THEME_MODE_SYSTEM

        # 示波器目标刷新帧率（默认 60 FPS，支持 60 FPS / 30 FPS 双档实时热切）
        restored_fps = (
            loaded_settings.target_fps
            if (loaded_settings is not None and loaded_settings.target_fps in self.FPS_RENDER_INTERVALS_S)
            else self.DEFAULT_TARGET_FPS
        )
        self._target_fps: int = restored_fps
        self._render_min_interval_s: float = self.FPS_RENDER_INTERVALS_S[self._target_fps]
        self._syncing_target_fps: bool = False
        self._win_hires_timer_active: bool = False
        self._set_windows_hires_timer(self._target_fps >= 60)

        # 节流时间戳与缓存状态
        now = time.perf_counter()
        self._last_tick_t: float = now
        self._last_render_t: float = now
        self._last_stats_t: float = now
        self._last_theme_check_t: float = now
        self._latest_sensor_sample: Optional[SensorSample] = None
        self._sensor_ui_dirty: bool = False
        self._pending_pings: Dict[int, float] = {}
        self._last_error_dialog_t: float = 0.0

        # 收发数据终端 5 Hz 显示采样状态（限频完全位于 TerminalPanel 显示层，MainWindow 100% 无损转发全部 RX）
        self._terminal_sample_5hz: bool = (
            bool(loaded_settings.terminal_sample_5hz)
            if loaded_settings is not None
            else True
        )
        self._initial_dir_filter: str = (
            loaded_settings.terminal_dir_filter if loaded_settings is not None else "all"
        )
        self._syncing_terminal_rate: bool = False

        # 手动断开保护、物理串口热拔插自动重连与通道越限状态栏告警状态
        self._manual_disconnect_pending: bool = False
        self._error_disconnect_pending: bool = False
        self._last_connected_config: Optional[SerialConfig] = None
        self._last_connected_is_virtual: bool = False
        self._reconnecting: bool = False
        self._reconnect_attempt: int = 0
        self._reconnect_config: Optional[SerialConfig] = None
        self._reconnect_after_id: Optional[str] = None
        self._reconnect_last_error: str = ""
        self._reconnect_success_port: Optional[str] = None
        self._esp_log_detector: EspLogDetector = EspLogDetector()
        self._esp_reset_busy: bool = False
        self._esp_reset_thread: Optional[threading.Thread] = None
        self._esp_reset_poll_after_id: Optional[str] = None
        self._conn_generation: int = 0
        self._connected_transport_ref: Optional[Any] = None
        self._esp_reset_aborted: bool = False
        self._active_threshold_alarms: List[str] = []
        self._last_normal_status: str = (
            "就绪 · 已默认选中内置虚拟单片机 VIRTUAL-MCU，点击「打开串口」即可零硬件体验"
        )

        # 收发数据终端 Vivado 风格面板状态 ("normal" | "collapsed" | "maximized" | "floating")
        self._terminal_panel_mode: str = "normal"
        self._saved_sash_ratio: float = 0.56
        self._initial_sash_applied: bool = False
        self._initial_map_sash_done: bool = False
        self._floating_win: Optional[tk.Toplevel] = None
        self._floating_terminal: Optional[TerminalPanel] = None
        self._floating_maximized: bool = False

        # 必须先完成视口自适应高 DPI 同步与 Anthropic 主题初始化，再配置窗体尺寸与构建子控件
        init_dpi_scaling(self.root, override_scale=scale_override)
        initial_dark = (
            self._resolve_system_dark_mode()
            if self._theme_mode == THEME_MODE_SYSTEM
            else (self._theme_mode == THEME_MODE_DARK)
        )
        apply_theme(self.root, is_dark=initial_dark)
        self._win_w, self._win_h = self._configure_root_window()

        # 构建主界面层次
        self._build_layout()
        self._bind_shortcuts()
        apply_window_titlebar_theme(self.root, THEME.is_dark)

        # 校准左侧栏宽度，确保任何 DPI 下内容零水平裁切
        self._sidebar.fit_content_width()

        # 初次布局完成后显式设定上下分屏比例（56% 示波器 / 44% 终端），防止小视口压扁波形区
        self._schedule_sash_idle(self._apply_initial_sash)

        # 扫描可用串口（若无硬件会自动把 VIRTUAL-MCU 置于首位并默认选中）
        self.refresh_ports(preserve_selection=False)

        # 恢复持久化会话配置（端口、波特率、流控/DTR/RTS、自动重连、协议、编码、方向过滤、预设、阈值）
        if loaded_settings is not None:
            self._apply_loaded_settings(loaded_settings)

        self._sync_status_summary()

        # 启动非阻塞事件轮询循环
        self._schedule_next_poll()

        # 可选：启动时自动连接内置虚拟单片机，方便答辩演示或一键测试
        if auto_connect_sim:
            self._quick_sim_after_id = self.root.after(150, self._quick_connect_virtual_mcu)

    # ------------------------------------------------------------------
    # 窗体初始化与响应式高分屏几何计算
    # ------------------------------------------------------------------
    def _configure_root_window(self) -> tuple[int, int]:
        self.root.title("L1-PC-024 串口调试助手上位机 — 多通道遥测与闭环控制工作站")

        wx, wy, ww, wh = METRICS.work_x, METRICS.work_y, METRICS.work_w, METRICS.work_h
        max_w = min(ww - dp(16), int(ww * 0.94))
        max_h = min(wh - dp(20), int(wh * 0.94))
        max_w = max(min(ww, dp(640)), max_w)
        max_h = max(min(wh, dp(480)), max_h)

        win_w = min(dp(1420), max_w)
        win_h = min(dp(850), max_h)

        min_w = min(win_w, max(560, min(ww - dp(32), dp(960))))
        min_h = min(win_h, max(420, min(wh - dp(32), dp(580))))
        self.root.minsize(min_w, min_h)

        est_outer_w = win_w + int(round(16 * METRICS.raw_scale))
        est_outer_h = win_h + int(round(38 * METRICS.raw_scale))
        pos_x = wx + max(0, (ww - est_outer_w) // 2)
        pos_y = wy + max(0, (wh - est_outer_h) // 2)
        self.root.geometry(f"{win_w}x{win_h}+{pos_x}+{pos_y}")

        self.root.protocol("WM_DELETE_WINDOW", self.close)
        return win_w, win_h

    def _build_layout(self) -> None:
        self.root.grid_columnconfigure(0, weight=1)
        self.root.grid_rowconfigure(2, weight=1)

        # Row 0: 顶部应用编辑风标题栏
        self._build_header_bar()

        # Row 1: 可关闭燕麦+陶土色波特率异常告警横幅（防坑 2，默认隐藏）
        self._build_baud_warning_banner()

        # Row 2: 中部主工作区（暖象牙底色 #F0EEE6：左配置与控制栏 + 右上下分屏示波器与终端）
        workspace = ttk.Frame(
            self.root,
            style="TFrame",
            padding=(dp(10), dp(6), dp(10), dp(6)),
        )
        workspace.grid(row=2, column=0, sticky="nsew")
        workspace.grid_rowconfigure(0, weight=1)
        workspace.grid_columnconfigure(1, weight=1)

        # 左侧自适应滚动边栏（按当前 DPI 与工作区宽度计算，杜绝高分屏挤压或小屏溢出）
        sidebar_w = min(dp(376), max(dp(320), int(self._win_w * 0.30)))
        max_sidebar_w = min(dp(430), max(sidebar_w, int(self._win_w * 0.34)))
        self._sidebar = ScrollableSidebar(
            workspace,
            width=sidebar_w,
            max_width=max_sidebar_w,
            scaled=False,
        )
        self._sidebar.grid(row=0, column=0, sticky="ns", padx=(0, dp(12)))

        self.control_panel = ControlPanel(
            self._sidebar.inner,
            on_refresh_ports=self.refresh_ports,
            on_connect=self._on_connect,
            on_disconnect=self._on_disconnect,
            on_protocol_mode_change=self._on_protocol_mode_change,
            on_reset_stats=self._on_reset_stats,
            on_dtr_change=self._on_dtr_change,
            on_rts_change=self._on_rts_change,
            on_auto_reconnect_change=self._on_auto_reconnect_change,
            on_cancel_reconnect=self._on_cancel_reconnect,
            on_esp_reset=self._on_esp_reset,
            on_esp_bootloader=self._on_esp_bootloader,
            on_esp_reset_mode_change=self._on_esp_reset_mode_change,
        )
        self.control_panel.pack(fill=tk.X, expand=False)

        self.device_panel = DevicePanel(
            self._sidebar.inner,
            on_led_action=self._on_led_action,
            on_set_rate=self._on_set_rate,
            on_ping=self._on_ping,
            on_sim_mode_change=self._on_sim_mode_change,
            on_sim_inject_crc=self._on_sim_inject_crc,
            on_sim_inject_drop=self._on_sim_inject_drop,
            on_sim_inject_garble=self._on_sim_inject_garble,
            on_sim_baud_mismatch_toggle=self._on_sim_baud_mismatch_toggle,
            on_threshold_alarm=self._on_threshold_alarm,
            on_thresholds_changed=self._on_thresholds_changed,
        )
        self.device_panel.pack(fill=tk.X, expand=False)

        # 右侧主区域：上下可拖拽分屏（上：4通道示波器+回放条；下：无损收发终端）
        self._right_pane = ttk.PanedWindow(workspace, orient=tk.VERTICAL)
        self._right_pane.grid(row=0, column=1, sticky="nsew")
        self._right_pane.bind("<Configure>", self._on_right_pane_configure)
        self._right_pane.bind("<Map>", self._on_right_pane_map, add="+")

        self.waveform_canvas = WaveformCanvas(
            self._right_pane,
            on_status=self.set_status,
            on_fps_target_change=self._on_fps_target_change,
            default_target_fps=self._target_fps,
        )
        self._docked_terminal = TerminalPanel(
            self._right_pane,
            on_send_text=self._on_send_text,
            on_send_hex=self._on_send_hex,
            on_encoding_change=self._on_encoding_change,
            on_status=self.set_status,
            on_rx_rate_mode_change=self._on_terminal_rx_rate_change,
            default_rx_sample_5hz=self._terminal_sample_5hz,
            rx_display_hz=(self.TERMINAL_RX_SAMPLE_HZ if self._terminal_sample_5hz else None),
            default_dir_filter=self._initial_dir_filter,
            on_presets_changed=self._on_presets_changed,
            on_collapse_toggle=self.toggle_terminal_collapse,
            on_maximize_toggle=self.toggle_terminal_maximize,
            on_float_toggle=self.toggle_terminal_float,
            is_floating=False,
        )
        self.terminal_panel: TerminalPanel = self._docked_terminal

        self._right_pane.add(self.waveform_canvas, weight=3)
        self._right_pane.add(self._docked_terminal, weight=2)

        # Row 3: 底部精简状态栏
        self._build_status_bar()

    def _build_header_bar(self) -> None:
        header = ttk.Frame(self.root, style="Header.TFrame", padding=(dp(16), dp(6)))
        header.grid(row=0, column=0, sticky="ew")

        left = ttk.Frame(header, style="Header.TFrame")
        left.pack(side=tk.LEFT)

        # 陶土色产品编号徽标
        self._header_badge = tk.Label(
            left,
            text="L1-PC-024",
            bg=THEME.accent,
            fg=THEME.accent_fg,
            font=FONTS.eyebrow,
            padx=dp(8),
            pady=dp(2),
        )
        self._header_badge.pack(side=tk.LEFT, padx=(0, dp(10)))

        ttk.Label(
            left,
            text="串口调试助手上位机",
            style="Header.TLabel",
        ).pack(side=tk.LEFT)

        # 竖向发丝分隔线
        self._header_vdiv = tk.Frame(left, bg=THEME.border, width=1, height=dp(16))
        self._header_vdiv.pack(
            side=tk.LEFT, padx=dp(12),
        )

        ttk.Label(
            left,
            text="二进制帧 · CSV 混流 · 四通道实时示波器 · 虚拟 MCU 闭环",
            style="HeaderMuted.TLabel",
        ).pack(side=tk.LEFT)

        right = ttk.Frame(header, style="Header.TFrame")
        right.pack(side=tk.RIGHT)

        self._quick_sim_btn = ttk.Button(
            right,
            text="一键连接虚拟 MCU",
            style="Primary.TButton",
            command=self._quick_connect_virtual_mcu,
        )
        self._quick_sim_btn.pack(side=tk.RIGHT, padx=(dp(10), 0))

        # 主题模式切换器（默认「跟随系统」，支持在线热切浅色/深色）
        self._theme_var = tk.StringVar(
            value=self._theme_mode_to_label.get(self._theme_mode, "跟随系统")
        )
        self._theme_combo = ttk.Combobox(
            right,
            textvariable=self._theme_var,
            values=[lbl for lbl, _ in self.THEME_OPTIONS],
            state="readonly",
            width=8,
            font=FONTS.small,
        )
        self._theme_combo.pack(side=tk.RIGHT, padx=(dp(4), 0))
        self._theme_combo.bind("<<ComboboxSelected>>", self._on_theme_combo_selected)

        ttk.Label(
            right,
            text="主题:",
            style="HeaderMuted.TLabel",
        ).pack(side=tk.RIGHT, padx=(dp(12), 0))

        ttk.Label(
            right,
            text="F5 刷新 · Ctrl+F 搜索 · Ctrl+Enter 发送 · Ctrl+L 清空",
            style="HeaderMuted.TLabel",
        ).pack(side=tk.RIGHT)

        # 顶栏底部 1px 发丝分割线
        self._header_bot_div = tk.Frame(self.root, bg=THEME.border, height=1)
        self._header_bot_div.grid(row=0, column=0, sticky="sew")

    def _build_baud_warning_banner(self) -> None:
        """构建顶部可关闭燕麦底 + 陶土色条波特率异常告警横幅（防坑 2），默认不占位隐藏。"""
        self._baud_banner = tk.Frame(
            self.root,
            bg=THEME.warning_bg,
            highlightbackground=THEME.warning_border,
            highlightthickness=1,
            bd=0,
        )
        # 左侧陶土强调竖条
        self._baud_banner_stripe = tk.Frame(
            self._baud_banner, bg=THEME.warning_accent, width=dp(4),
        )
        self._baud_banner_stripe.pack(side=tk.LEFT, fill=tk.Y)

        self._baud_banner_body = tk.Frame(
            self._baud_banner, bg=THEME.warning_bg, padx=dp(12), pady=dp(8),
        )
        self._baud_banner_body.pack(side=tk.LEFT, fill=tk.X, expand=True)

        self._baud_banner_title = tk.Label(
            self._baud_banner_body,
            text="检测到持续乱码或帧同步异常，疑似波特率不匹配",
            bg=THEME.warning_bg,
            fg=THEME.text_primary,
            font=FONTS.ui_medium,
            anchor="w",
        )
        self._baud_banner_title.pack(fill=tk.X)

        self._baud_banner_detail = tk.Label(
            self._baud_banner_body,
            text="请核对上位机与下位机波特率设置（常用推荐值：9600 / 74880 / 115200 / 921600），或确认数据位/校验位一致。",
            bg=THEME.warning_bg,
            fg=THEME.text_secondary,
            font=FONTS.small,
            anchor="w",
            justify=tk.LEFT,
        )
        self._baud_banner_detail.pack(fill=tk.X, pady=(dp(2), 0))

        ttk.Button(
            self._baud_banner,
            text="知道了",
            style="Warning.TButton",
            command=self.hide_baud_warning,
        ).pack(side=tk.RIGHT, padx=dp(12), pady=dp(8))

    def _build_status_bar(self) -> None:
        # 顶部分割发丝线 + 状态栏容器
        outer = tk.Frame(self.root, bg=THEME.bg_header, bd=0)
        self._status_outer = outer
        outer.grid(row=3, column=0, sticky="ew")
        self._status_top_div = tk.Frame(outer, bg=THEME.border, height=1)
        self._status_top_div.pack(fill=tk.X)

        bar = ttk.Frame(outer, style="StatusBar.TFrame", padding=(dp(14), dp(4)))
        bar.pack(fill=tk.X)

        self._status_lbl = ttk.Label(
            bar,
            text="就绪 · 已默认选中内置虚拟单片机 VIRTUAL-MCU，点击「打开串口」即可零硬件体验",
            style="StatusBar.TLabel",
        )
        self._status_lbl.pack(side=tk.LEFT)

        self._summary_lbl = ttk.Label(
            bar,
            text="○ 未连接 · AUTO · UTF-8",
            style="StatusBarMono.TLabel",
        )
        self._summary_lbl.pack(side=tk.RIGHT)

    def _bind_shortcuts(self) -> None:
        self.root.bind("<F5>", lambda _e: self.refresh_ports())
        self.root.bind("<Control-f>", self._on_ctrl_f)
        self.root.bind("<Control-F>", self._on_ctrl_f)
        self.root.bind("<Control-l>", lambda _e: self.terminal_panel.clear_rx())
        self.root.bind("<Control-L>", lambda _e: self.terminal_panel.clear_rx())
        self.root.bind("<Destroy>", self._on_root_destroy, add="+")

    def _on_ctrl_f(self, _event: tk.Event) -> str:
        if self._terminal_panel_mode == "collapsed":
            self._restore_normal_split()
        self.terminal_panel.focus_search()
        return "break"

    def _on_root_destroy(self, event: tk.Event) -> None:
        if event.widget is self.root:
            self._set_windows_hires_timer(False)

    def _set_windows_hires_timer(self, enable: bool) -> None:
        """在 Windows 下按需申请/释放 1ms 进程级定时器精度（60 FPS 模式开启，30 FPS 模式及退出时释放）。"""
        if sys.platform != "win32":
            return
        want = bool(enable)
        if want == self._win_hires_timer_active:
            return
        try:
            winmm = ctypes.windll.winmm
            if want:
                if winmm.timeBeginPeriod(1) == 0:
                    self._win_hires_timer_active = True
            else:
                winmm.timeEndPeriod(1)
                self._win_hires_timer_active = False
        except Exception:
            pass

    # ------------------------------------------------------------------
    # Windows 深色模式实时跟随与全组件热切换
    # ------------------------------------------------------------------
    @staticmethod
    def _resolve_system_dark_mode() -> bool:
        """探测当前系统深色模式状态。"""
        return bool(detect_windows_dark_mode())

    def get_theme_mode(self) -> str:
        """返回当前主题模式 (`'system'` | `'light'` | `'dark'`)。"""
        return self._theme_mode

    def set_theme_mode(self, mode: str) -> None:
        """设置主题模式（支持 `'system'`/`'light'`/`'dark'` 或 `'跟随系统'`/`'浅色模式'`/`'深色模式'`）并立即生效。"""
        key = mode.strip()
        if key in self._theme_label_to_mode:
            resolved_mode = self._theme_label_to_mode[key]
        elif key.lower() in self._theme_mode_to_label:
            resolved_mode = key.lower()
        else:
            raise ValueError(f"未知的主题模式: {mode!r}（可选: 'system', 'light', 'dark'）")

        self._theme_mode = resolved_mode
        label = self._theme_mode_to_label[resolved_mode]
        if self._theme_var.get() != label:
            self._theme_var.set(label)

        if resolved_mode == THEME_MODE_SYSTEM:
            target_dark = self._resolve_system_dark_mode()
        else:
            target_dark = resolved_mode == THEME_MODE_DARK

        self.apply_live_theme(target_dark)
        theme_zh = "深色" if THEME.is_dark else "浅色"
        self.set_status(f"已切换主题模式为「{label}」（当前生效：{theme_zh}）")

    def apply_live_theme(self, is_dark: bool) -> None:
        """在运行期无缝热切换全界面深浅色主题，100% 刷新全部 ttk 与原生 tk 控件（含独立浮出终端窗口）。"""
        apply_theme(self.root, is_dark=bool(is_dark))
        self.refresh_theme()
        refresh_widget_tree_theme(self.root)
        apply_window_titlebar_theme(self.root, THEME.is_dark)
        if self._floating_win is not None:
            try:
                if self._floating_win.winfo_exists():
                    apply_window_titlebar_theme(self._floating_win, THEME.is_dark)
            except tk.TclError:
                pass

    def refresh_theme(self) -> None:
        """刷新主窗口顶栏、波特率告警条、状态栏及全部子面板的颜色。"""
        self.root.configure(bg=THEME.bg_root)
        self._header_badge.configure(bg=THEME.accent, fg=THEME.accent_fg)
        self._header_vdiv.configure(bg=THEME.border)
        self._header_bot_div.configure(bg=THEME.border)

        self._baud_banner.configure(
            bg=THEME.warning_bg,
            highlightbackground=THEME.warning_border,
        )
        self._baud_banner_stripe.configure(bg=THEME.warning_accent)
        self._baud_banner_body.configure(bg=THEME.warning_bg)
        self._baud_banner_title.configure(bg=THEME.warning_bg, fg=THEME.text_primary)
        self._baud_banner_detail.configure(bg=THEME.warning_bg, fg=THEME.text_secondary)

        self._status_outer.configure(bg=THEME.bg_header)
        self._status_top_div.configure(bg=THEME.border)
        if self._active_threshold_alarms:
            self._status_lbl.configure(foreground=THEME.danger)
        else:
            self._status_lbl.configure(foreground=THEME.text_secondary)

        self._sidebar.refresh_theme()
        self.control_panel.refresh_theme()
        self.device_panel.refresh_theme()
        self.waveform_canvas.refresh_theme()
        self._docked_terminal.refresh_theme()
        if self._floating_terminal is not None and self._floating_terminal is not self._docked_terminal:
            try:
                if self._floating_terminal.winfo_exists():
                    self._floating_terminal.refresh_theme()
            except tk.TclError:
                pass
        if self._floating_win is not None:
            try:
                if self._floating_win.winfo_exists():
                    self._floating_win.configure(bg=THEME.bg_root)
            except tk.TclError:
                pass
        self._sync_status_summary()

    def _on_theme_combo_selected(self, _event: tk.Event) -> None:
        self.set_theme_mode(self._theme_var.get())

    # ------------------------------------------------------------------
    # 波特率告警横幅控制与状态栏辅助
    # ------------------------------------------------------------------
    def show_baud_warning(
        self,
        warning: BaudWarning,
        *,
        timestamp_s: Optional[float] = None,
    ) -> None:
        """弹出顶部燕麦+陶土色波特率异常告警横幅（防坑 2 可视化闭环）。"""
        ratio_pct = warning.garble_ratio * 100.0
        bauds = " / ".join(str(b) for b in warning.suggested_baudrates)
        self._baud_banner_title.configure(
            text=f"疑似波特率不匹配告警（异常占比 {ratio_pct:.1f}%）",
        )
        self._baud_banner_detail.configure(
            text=(
                f"诊断原因：{warning.reason_zh}  ·  "
                f"排查建议：请关闭串口后核对下位机波特率（常用：{bauds}），并确认 8N1 与 TX/RX 共地接线。"
            ),
        )
        self._baud_banner.grid(row=1, column=0, sticky="ew", padx=dp(12), pady=(dp(8), 0))
        self.terminal_panel.append_system_message(
            f"波特率异常告警：{warning.reason_zh}（建议核对 {bauds}）",
            level="warn",
            timestamp_s=warning.timestamp_s if timestamp_s is None else timestamp_s,
        )
        self.set_status("检测到疑似波特率不匹配，请查看顶部排查建议")

    def hide_baud_warning(self) -> None:
        """收起顶部波特率告警横幅。"""
        self._baud_banner.grid_forget()

    def set_status(self, message: str) -> None:
        """更新底部左侧状态提示文案（存在活动越限告警时保留告警高亮，待告警解除后自动恢复）。"""
        self._last_normal_status = message
        if not self._active_threshold_alarms:
            self._status_lbl.configure(text=message, foreground=THEME.text_secondary)

    def _on_threshold_alarm(self, alarms: List[str]) -> None:
        """4 通道越限告警状态栏回调：越限时高亮珊瑚错误红，恢复正常时还原状态栏前景色。"""
        if alarms:
            self._active_threshold_alarms = list(alarms)
            self._status_lbl.configure(
                text="⚠ 越限告警: " + " | ".join(alarms),
                foreground=THEME.danger,
            )
        else:
            self._active_threshold_alarms = []
            self._status_lbl.configure(
                text=self._last_normal_status,
                foreground=THEME.text_secondary,
            )

    def _on_thresholds_changed(self, _thresholds: List[Dict[str, Any]]) -> None:
        """通道阈值配置变更后立即落盘持久化。"""
        self.save_current_settings()

    def _on_presets_changed(self, _presets: List[Dict[str, Any]]) -> None:
        """自定义快捷发送预设变更后立即落盘持久化。"""
        self.save_current_settings()

    def _apply_loaded_settings(self, settings: AppSettings) -> None:
        """将启动加载的 AppSettings 还原至左侧串口面板、阈值告警与右侧终端面板。"""
        if hasattr(self.control_panel, "apply_settings"):
            self.control_panel.apply_settings(settings)
        self.serial_manager.set_protocol_mode(self.control_panel.get_protocol_mode())

        enc = TextEncoding.GBK if settings.encoding == "gbk" else TextEncoding.UTF8
        self.terminal_panel.set_encoding(enc, notify=False)
        self.serial_manager.set_text_encoding(enc)
        self.terminal_panel.set_direction_filter(settings.terminal_dir_filter)
        self.terminal_panel.import_custom_presets(settings.custom_presets)

        if hasattr(self.device_panel, "set_thresholds"):
            self.device_panel.set_thresholds(settings.thresholds)

    def export_current_settings(self) -> AppSettings:
        """汇总当前窗口所有可持久化偏好、串口配置、自定义预设与通道阈值为 AppSettings。"""
        ctrl_fields: Dict[str, Any] = (
            self.control_panel.export_settings_fields()
            if hasattr(self.control_panel, "export_settings_fields")
            else {}
        )
        thresholds: List[Dict[str, Any]] = (
            self.device_panel.get_thresholds()
            if hasattr(self.device_panel, "get_thresholds")
            else AppSettings().thresholds
        )
        merged: Dict[str, Any] = {
            **ctrl_fields,
            "encoding": self.terminal_panel.get_encoding().value,
            "theme_mode": self._theme_mode,
            "target_fps": self._target_fps,
            "terminal_sample_5hz": self._terminal_sample_5hz,
            "terminal_dir_filter": self.terminal_panel.get_direction_filter(),
            "esp_reset_mode": (
                self.control_panel.get_esp_reset_mode()
                if hasattr(self.control_panel, "get_esp_reset_mode")
                else "auto"
            ),
            "custom_presets": self.terminal_panel.export_custom_presets(),
            "thresholds": thresholds,
        }
        return AppSettings.from_dict(merged)

    def save_current_settings(self) -> Optional[Path]:
        """将当前会话配置原子落盘至 `self._settings_path`（仅当启用持久化时生效）。"""
        if not self._enable_persistence:
            return None
        try:
            return save_settings(self.export_current_settings(), self._settings_path)
        except Exception:
            return None

    def get_target_fps(self) -> int:
        """返回当前示波器目标刷新帧率 (60 或 30)。"""
        return self._target_fps

    def set_target_fps(self, fps: int) -> None:
        """设置示波器目标刷新帧率 (60 或 30)，更新渲染限频阈值并同步工具栏与状态栏。"""
        fps_val = int(fps)
        if fps_val not in self.FPS_RENDER_INTERVALS_S:
            valid = ", ".join(str(k) for k in self.FPS_RENDER_INTERVALS_S)
            raise ValueError(f"不支持的目标帧率: {fps!r}（可选: {valid}）")

        self._target_fps = fps_val
        self._render_min_interval_s = self.FPS_RENDER_INTERVALS_S[fps_val]
        self._set_windows_hires_timer(fps_val >= 60)
        self._syncing_target_fps = True
        try:
            if hasattr(self, "waveform_canvas"):
                self.waveform_canvas.set_target_fps(fps_val)
        finally:
            self._syncing_target_fps = False

        self._sync_status_summary()
        mode_zh = "丝滑高帧率" if fps_val == 60 else "省电节能"
        display_fps = 50 if fps_val == 60 else fps_val
        self.set_status(f"示波器刷新率已切换为 {display_fps} FPS（{mode_zh}模式）")

    def _on_fps_target_change(self, fps: int) -> None:
        if self._syncing_target_fps:
            return
        self.set_target_fps(fps)

    # ------------------------------------------------------------------
    # 收发数据终端 5 Hz 采样控制与 Vivado 风格面板展开 / 收起 / 浮出控制
    # ------------------------------------------------------------------
    def get_terminal_rx_sample_5hz(self) -> bool:
        """返回收发数据终端是否处于 5 Hz (1秒采集5次) 采样模式。"""
        return self._terminal_sample_5hz

    def set_terminal_rx_sample_5hz(self, enabled: bool) -> None:
        """切换收发数据终端 RX 显示采样模式（True=5 Hz 1秒5次显示，False=全速显示；后台均 100% 无损存储）。"""
        want = bool(enabled)
        self._terminal_sample_5hz = want
        target_hz: Optional[float] = self.TERMINAL_RX_SAMPLE_HZ if want else None
        self._syncing_terminal_rate = True
        try:
            self._docked_terminal.set_rx_sample_5hz(want)
            self._docked_terminal.set_rx_display_hz(target_hz)
            if self._floating_terminal is not None:
                try:
                    if self._floating_terminal.winfo_exists():
                        self._floating_terminal.set_rx_sample_5hz(want)
                        self._floating_terminal.set_rx_display_hz(target_hz)
                except tk.TclError:
                    pass
        finally:
            self._syncing_terminal_rate = False

        if want:
            self.set_status("收发数据终端已切换为 5 Hz 显示采样（1秒显示5次，后台100%无损存储）")
        else:
            self.set_status("收发数据终端已切换为全速实时显示模式")

    def _on_terminal_rx_rate_change(self, is_5hz: bool) -> None:
        if self._syncing_terminal_rate:
            return
        self.set_terminal_rx_sample_5hz(is_5hz)

    def get_terminal_panel_mode(self) -> str:
        """返回收发数据终端当前窗体布局状态: 'normal' | 'collapsed' | 'maximized' | 'floating'。"""
        return self._terminal_panel_mode

    def _pane_has(self, widget: tk.Misc) -> bool:
        try:
            return str(widget) in self._right_pane.panes()
        except tk.TclError:
            return False

    def _capture_sash_ratio(self) -> None:
        if self._terminal_panel_mode != "normal":
            return
        try:
            if len(self._right_pane.panes()) < 2:
                return
            pane_h = int(self._right_pane.winfo_height())
            if pane_h <= dp(120):
                return
            sash = int(self._right_pane.sashpos(0))
            if dp(80) <= sash <= pane_h - dp(80):
                self._saved_sash_ratio = max(0.20, min(0.85, sash / float(pane_h)))
        except tk.TclError:
            pass

    def _cancel_sash_idle(self) -> None:
        if self._sash_after_id is not None:
            try:
                self.root.after_cancel(self._sash_after_id)
            except Exception:
                pass
            self._sash_after_id = None

    def _schedule_sash_idle(self, callback: Any) -> None:
        if self._closing:
            return
        self._cancel_sash_idle()
        try:
            if self.root.winfo_exists():
                self._sash_after_id = self.root.after_idle(callback)
        except tk.TclError:
            self._sash_after_id = None

    def _apply_collapsed_sash(self) -> None:
        self._sash_after_id = None
        if self._closing or self._terminal_panel_mode != "collapsed":
            return
        try:
            if not self.root.winfo_exists():
                return
            if len(self._right_pane.panes()) < 2:
                return
            pane_h = int(self._right_pane.winfo_height())
            if pane_h <= dp(80):
                return
            hdr_h = self._docked_terminal.get_header_height()
            target = max(dp(120), pane_h - hdr_h - dp(4))
            self._right_pane.sashpos(0, target)
        except tk.TclError:
            pass

    def _apply_saved_sash(self) -> None:
        self._sash_after_id = None
        if self._closing or self._terminal_panel_mode != "normal":
            return
        try:
            if not self.root.winfo_exists():
                return
            if len(self._right_pane.panes()) < 2:
                return
            pane_h = int(self._right_pane.winfo_height())
            if pane_h <= dp(160):
                return
            target = int(round(pane_h * self._saved_sash_ratio))
            target = max(dp(180), min(pane_h - dp(120), target))
            self._right_pane.sashpos(0, target)
        except tk.TclError:
            pass

    def _apply_initial_sash(self) -> None:
        self._sash_after_id = None
        if self._closing or self._initial_sash_applied or self._terminal_panel_mode != "normal":
            return
        try:
            if not self.root.winfo_exists():
                return
            if len(self._right_pane.panes()) < 2:
                return
            pane_h = int(self._right_pane.winfo_height())
            if pane_h <= dp(200):
                return
            target = int(round(pane_h * self._saved_sash_ratio))
            target = max(dp(180), min(pane_h - dp(120), target))
            self._right_pane.sashpos(0, target)
            if pane_h >= int(self._win_h * 0.65):
                self._initial_sash_applied = True
        except tk.TclError:
            pass

    def _on_right_pane_map(self, _event: tk.Event) -> None:
        if self._closing or self._initial_map_sash_done or self._terminal_panel_mode != "normal":
            return
        self._initial_map_sash_done = True
        self._initial_sash_applied = False
        self._schedule_sash_idle(self._apply_initial_sash)

    def _on_right_pane_configure(self, _event: tk.Event) -> None:
        if self._closing:
            return
        if self._terminal_panel_mode == "collapsed":
            self._schedule_sash_idle(self._apply_collapsed_sash)
        elif not self._initial_sash_applied and self._terminal_panel_mode == "normal":
            self._schedule_sash_idle(self._apply_initial_sash)

    def _restore_normal_split(self) -> None:
        """恢复右侧上下分屏（上：示波器 weight=3，下：停靠终端 weight=2）。"""
        self._terminal_panel_mode = "normal"
        self._docked_terminal.set_panel_window_state(
            collapsed=False,
            maximized=False,
            floating=False,
        )
        if not self._pane_has(self.waveform_canvas):
            if self._pane_has(self._docked_terminal):
                self._right_pane.insert(0, self.waveform_canvas, weight=3)
            else:
                self._right_pane.add(self.waveform_canvas, weight=3)
        else:
            self._right_pane.pane(self.waveform_canvas, weight=3)

        if not self._pane_has(self._docked_terminal):
            self._right_pane.add(self._docked_terminal, weight=2)
        else:
            self._right_pane.pane(self._docked_terminal, weight=2)

        try:
            self._right_pane.update_idletasks()
            self._apply_saved_sash()
            self._schedule_sash_idle(self._apply_saved_sash)
        except tk.TclError:
            pass

    def toggle_terminal_collapse(self) -> None:
        """Vivado 按钮 1（—）：收起/展开收发终端面板；独立浮出时最小化浮出窗口。"""
        if self._terminal_panel_mode == "floating" and self._floating_win is not None:
            try:
                if self._floating_win.winfo_exists():
                    self._floating_win.iconify()
                    self.set_status("独立收发终端窗口已最小化")
            except tk.TclError:
                pass
            return

        if self._terminal_panel_mode == "collapsed":
            self._restore_normal_split()
            self.set_status("已展开收发数据终端面板")
            return

        if self._terminal_panel_mode == "normal":
            self._capture_sash_ratio()

        if not self._pane_has(self.waveform_canvas):
            if self._pane_has(self._docked_terminal):
                self._right_pane.insert(0, self.waveform_canvas, weight=1)
            else:
                self._right_pane.add(self.waveform_canvas, weight=1)
        else:
            self._right_pane.pane(self.waveform_canvas, weight=1)

        if not self._pane_has(self._docked_terminal):
            self._right_pane.add(self._docked_terminal, weight=0)
        else:
            self._right_pane.pane(self._docked_terminal, weight=0)

        self._terminal_panel_mode = "collapsed"
        self._docked_terminal.set_panel_window_state(
            collapsed=True,
            maximized=False,
            floating=False,
        )
        try:
            self._right_pane.update_idletasks()
            self._apply_collapsed_sash()
            self._schedule_sash_idle(self._apply_collapsed_sash)
        except tk.TclError:
            pass
        self.set_status("已收起收发数据终端，波形示波器已扩展至主视图")

    def toggle_terminal_maximize(self) -> None:
        """Vivado 按钮 2（□/❐）：将终端最大化展开至右侧 100% 高度或还原分屏；浮出态切换独立窗最大化。"""
        if self._terminal_panel_mode == "floating" and self._floating_win is not None:
            try:
                if not self._floating_win.winfo_exists():
                    return
                if self._floating_maximized:
                    self._floating_win.state("normal")
                    self._floating_maximized = False
                else:
                    try:
                        self._floating_win.state("zoomed")
                    except tk.TclError:
                        self._floating_win.geometry(
                            f"{METRICS.work_w}x{METRICS.work_h}+{METRICS.work_x}+{METRICS.work_y}"
                        )
                    self._floating_maximized = True
                if self._floating_terminal is not None:
                    self._floating_terminal.set_panel_window_state(
                        collapsed=False,
                        maximized=self._floating_maximized,
                        floating=True,
                    )
            except tk.TclError:
                pass
            return

        if self._terminal_panel_mode == "maximized":
            self._restore_normal_split()
            self.set_status("已还原示波器与收发终端上下分屏布局")
            return

        if self._terminal_panel_mode == "normal":
            self._capture_sash_ratio()

        self._terminal_panel_mode = "maximized"
        self._docked_terminal.set_panel_window_state(
            collapsed=False,
            maximized=True,
            floating=False,
        )
        if self._pane_has(self.waveform_canvas):
            self._right_pane.forget(self.waveform_canvas)
        if not self._pane_has(self._docked_terminal):
            self._right_pane.add(self._docked_terminal, weight=1)
        else:
            self._right_pane.pane(self._docked_terminal, weight=1)
        self.set_status("已最大化展开收发数据终端（再次点击右上角 ❐ 可还原分屏）")

    def toggle_terminal_float(self) -> None:
        """Vivado 按钮 3（↗/↙）：在独立浮出窗口与主窗口停靠之间无损切换。"""
        if self._terminal_panel_mode == "floating":
            self.dock_terminal()
        else:
            self._float_terminal()

    def _float_terminal(self) -> None:
        if self._terminal_panel_mode == "floating" and self._floating_win is not None:
            try:
                if self._floating_win.winfo_exists():
                    self._floating_win.deiconify()
                    self._floating_win.lift()
                    self._floating_win.focus_force()
                    return
            except tk.TclError:
                pass

        if self._terminal_panel_mode == "normal":
            self._capture_sash_ratio()

        self._docked_terminal.stop_timed_send()
        self._docked_terminal.hide_tooltips()
        self._docked_terminal.flush_pending_display(force=True)
        snapshot = self._docked_terminal.export_state()

        # 主窗口右侧释放给示波器 100% 占满
        if self._pane_has(self._docked_terminal):
            self._right_pane.forget(self._docked_terminal)
        if not self._pane_has(self.waveform_canvas):
            self._right_pane.add(self.waveform_canvas, weight=1)
        else:
            self._right_pane.pane(self.waveform_canvas, weight=1)

        # 构建独立可缩放 Toplevel 窗口（同步 Anthropic 主题与 Windows DWM 深色标题栏）
        fwin = tk.Toplevel(self.root)
        fwin.title("收发数据终端 — L1-PC-024")
        fwin.configure(bg=THEME.bg_root)

        wx, wy, ww, wh = METRICS.work_x, METRICS.work_y, METRICS.work_w, METRICS.work_h
        max_fw = max(min(ww, dp(520)), ww - dp(40))
        max_fh = max(min(wh, dp(360)), wh - dp(60))
        fw = min(dp(920), max_fw)
        fh = min(dp(620), max_fh)
        fx = wx + max(0, (ww - fw) // 2)
        fy = wy + max(0, (wh - fh) // 2)
        fwin.geometry(f"{fw}x{fh}+{fx}+{fy}")
        fwin.minsize(min(fw, dp(560)), min(fh, dp(360)))
        fwin.grid_columnconfigure(0, weight=1)
        fwin.grid_rowconfigure(0, weight=1)

        shell = ttk.Frame(fwin, style="TFrame", padding=(dp(10), dp(10)))
        shell.grid(row=0, column=0, sticky="nsew")
        shell.grid_columnconfigure(0, weight=1)
        shell.grid_rowconfigure(0, weight=1)

        fpanel = TerminalPanel(
            shell,
            on_send_text=self._on_send_text,
            on_send_hex=self._on_send_hex,
            on_encoding_change=self._on_encoding_change,
            on_status=self.set_status,
            on_rx_rate_mode_change=self._on_terminal_rx_rate_change,
            default_rx_sample_5hz=self._terminal_sample_5hz,
            rx_display_hz=(self.TERMINAL_RX_SAMPLE_HZ if self._terminal_sample_5hz else None),
            default_dir_filter=self._docked_terminal.get_direction_filter(),
            on_presets_changed=self._on_presets_changed,
            on_collapse_toggle=self.toggle_terminal_collapse,
            on_maximize_toggle=self.toggle_terminal_maximize,
            on_float_toggle=self.toggle_terminal_float,
            is_floating=True,
        )
        fpanel.grid(row=0, column=0, sticky="nsew")
        fpanel.import_state(snapshot)
        fpanel.set_panel_window_state(collapsed=False, maximized=False, floating=True)

        fwin.protocol("WM_DELETE_WINDOW", self.dock_terminal)
        fwin.bind("<F5>", lambda _e: self.refresh_ports())
        fwin.bind("<Control-f>", self._on_ctrl_f)
        fwin.bind("<Control-F>", self._on_ctrl_f)
        fwin.bind("<Control-l>", lambda _e: self.terminal_panel.clear_rx())
        fwin.bind("<Control-L>", lambda _e: self.terminal_panel.clear_rx())

        self._floating_win = fwin
        self._floating_terminal = fpanel
        self._floating_maximized = False
        self._terminal_panel_mode = "floating"
        self.terminal_panel = fpanel

        try:
            fwin.update_idletasks()
            apply_window_titlebar_theme(fwin, THEME.is_dark)
        except tk.TclError:
            pass
        self.set_status("收发数据终端已浮出为独立窗口，示波器已扩展至全屏")

    def dock_terminal(self) -> None:
        """将浮出的独立终端窗口 100% 无损合并回主窗口右侧下方。"""
        if self._terminal_panel_mode != "floating" and self._floating_win is None:
            return

        fwin = self._floating_win
        fpanel = self._floating_terminal
        self._floating_win = None
        self._floating_terminal = None
        self._floating_maximized = False

        snapshot = None
        if fpanel is not None:
            try:
                fpanel.stop_timed_send()
                fpanel.hide_tooltips()
                if not self._closing:
                    fpanel.flush_pending_display(force=True)
                    snapshot = fpanel.export_state()
            except Exception:
                snapshot = None

        self.terminal_panel = self._docked_terminal

        if fwin is not None:
            try:
                if fwin.winfo_exists():
                    fwin.destroy()
            except tk.TclError:
                pass
        fwin = None
        fpanel = None
        gc.collect()

        if self._closing:
            return

        if snapshot is not None:
            self._docked_terminal.import_state(snapshot)
        self._docked_terminal.refresh_theme()
        self._restore_normal_split()
        self.set_status("收发数据终端已停靠回主窗口")

    def _sync_status_summary(self) -> None:
        cfg = self.serial_manager.current_config
        enc = self.terminal_panel.get_encoding().value.upper()
        mode = self.control_panel.get_protocol_mode().value.upper()
        if self.serial_manager.is_connected and cfg is not None:
            conn_str = f"● {cfg.port} @ {cfg.baudrate} {cfg.bytesize}{cfg.parity}{cfg.stopbits:g}"
            fg_col = THEME.success_text
        else:
            conn_str = "○ 未连接"
            fg_col = THEME.text_muted
        # 内部 60 档因实测只能跑到约 50 FPS，故状态栏同步显示为 50 FPS
        fps_tag = f"{50 if self._target_fps == 60 else self._target_fps} FPS"
        if METRICS.density_factor < 0.99 or abs(METRICS.effective_percent - METRICS.dpi_percent) >= 2:
            dpi_tag = f"{METRICS.dpi_percent}% DPI (缩放 {METRICS.effective_percent}%)"
        else:
            dpi_tag = f"{METRICS.dpi_percent}% DPI"
        self._summary_lbl.configure(
            text=f"{conn_str}  ·  {mode}  ·  {enc}  ·  {fps_tag}  ·  {dpi_tag}",
            foreground=fg_col,
        )

    # ------------------------------------------------------------------
    # 串口连接、断开与虚拟 MCU 控制回调
    # ------------------------------------------------------------------
    def refresh_ports(self, preserve_selection: bool = True, *, silent: bool = False) -> None:
        """扫描本机所有物理 COM 口和已注册虚拟单片机端口。"""
        ports = self.serial_manager.list_ports()
        self.control_panel.set_ports(ports, preserve_selection=preserve_selection)
        has_virtual = any(p.device == VIRTUAL_MCU_PORT for p in ports)
        if not self.serial_manager.is_connected:
            self._quick_sim_btn.configure(state="normal" if has_virtual else "disabled")
        if not silent:
            self.set_status(f"端口扫描完成，共发现 {len(ports)} 个可用端口")

    def _quick_connect_virtual_mcu(self) -> None:
        """标题栏一键连接虚拟单片机快捷入口。"""
        self._quick_sim_after_id = None
        if self._closing or self.serial_manager.is_connected:
            return
        self.refresh_ports(preserve_selection=False)
        if not self.control_panel.select_port(VIRTUAL_MCU_PORT):
            messagebox.showinfo(
                "未发现虚拟单片机",
                "当前未注册 VIRTUAL-MCU 虚拟仿真设备。",
                parent=self.root,
            )
            return
        try:
            cfg = self.control_panel.build_serial_config()
        except ValueError as exc:
            messagebox.showwarning("参数无效", str(exc), parent=self.root)
            return
        self._on_connect(cfg)

    def _on_connect(self, config: SerialConfig) -> None:
        self._cancel_auto_reconnect(notify=False)
        self._manual_disconnect_pending = False
        self._error_disconnect_pending = False
        self._reconnect_success_port = None
        self.hide_baud_warning()
        self._pending_pings.clear()
        try:
            self.serial_manager.set_text_encoding(self.terminal_panel.get_encoding())
            self.serial_manager.open(config)
        except SerialOperationError as err:
            self._handle_serial_error(err, show_dialog=True)
            self.refresh_ports(preserve_selection=True, silent=True)
            return
        except Exception as exc:
            err = SerialOperationError(
                SerialErrorKind.UNKNOWN,
                config.port,
                f"打开串口 {config.port} 时发生未知异常：{exc}",
                "请检查串口驱动或重新插拔设备后重试。",
                raw_error=exc,
            )
            self._handle_serial_error(err, show_dialog=True)
            return

        self._apply_connected_ui(config)

    def _apply_connected_ui(
        self,
        config: Optional[SerialConfig],
        *,
        status_text: Optional[str] = None,
    ) -> None:
        transport = self.serial_manager.active_transport
        is_new_session = transport is not self._connected_transport_ref
        is_virtual = self._is_virtual_transport(transport)
        port_label = config.port if config else ""
        baud_label = f"{config.baudrate} bps" if config else ""

        self._manual_disconnect_pending = False
        self._error_disconnect_pending = False
        if config is not None:
            self._last_connected_config = config
            self._last_connected_is_virtual = is_virtual or (config.port == VIRTUAL_MCU_PORT)

        if is_new_session:
            self._connected_transport_ref = transport
            self._conn_generation += 1
            self._esp_log_detector.reset()
            self._esp_reset_aborted = False
            self._cancel_esp_reset_poll()
            self._esp_reset_busy = False

        if port_label and hasattr(self.control_panel, "select_port"):
            self.control_panel.select_port(port_label)
        self.control_panel.set_connected(
            True,
            banner_text=f"已连接 {port_label} ({baud_label})",
            is_virtual=is_virtual,
        )
        if is_new_session and hasattr(self.control_panel, "set_esp_reset_busy"):
            self.control_panel.set_esp_reset_busy(False)
        self.device_panel.set_connection_state(True, is_virtual=is_virtual)
        self.terminal_panel.set_connected(True)
        self._quick_sim_btn.configure(state="disabled")

        if is_virtual and transport is not None:
            mode = transport.get_output_mode() if hasattr(transport, "get_output_mode") else "binary"
            rate = transport.get_sample_rate() if hasattr(transport, "get_sample_rate") else 50
            self.device_panel.set_virtual_sim_state(
                output_mode=mode,
                sample_rate_hz=rate,
                baud_mismatch=False,
            )
            if hasattr(transport, "get_led_state"):
                try:
                    self.device_panel.update_led_state(transport.get_led_state())
                except Exception:
                    pass

        port_info = (
            self.serial_manager.get_port_info(port_label)
            if (not is_virtual and port_label and hasattr(self.serial_manager, "get_port_info"))
            else None
        )
        chip_suffix = (
            f" ({port_info.chip_hint})"
            if (port_info is not None and port_info.chip_hint and (port_info.is_espressif or "esp" in port_info.chip_hint.lower()))
            else ""
        )

        self._sync_status_summary()
        self.set_status(
            status_text
            if status_text is not None
            else f"已成功打开 {port_label} @ {baud_label}{chip_suffix}"
        )

    def _apply_disconnected_ui(self, banner: str = "", error_state: bool = False) -> None:
        self._connected_transport_ref = None
        self.hide_baud_warning()
        self._esp_log_detector.reset()
        if not error_state or self._esp_reset_poll_after_id is None:
            self._esp_reset_busy = False
            if hasattr(self.control_panel, "set_esp_reset_busy"):
                self.control_panel.set_esp_reset_busy(False)
        self.terminal_panel.flush_pending_display(force=True)
        self.terminal_panel.stop_timed_send()
        self.terminal_panel.set_connected(False)
        self.control_panel.set_connected(False, banner_text=banner, error_state=error_state)
        self.device_panel.set_connection_state(False, is_virtual=False)
        self._latest_sensor_sample = None
        self._sensor_ui_dirty = False
        self.device_panel.reset_telemetry()
        if self._active_threshold_alarms:
            self._active_threshold_alarms = []
            self._status_lbl.configure(
                text=self._last_normal_status,
                foreground=THEME.text_secondary,
            )
        self._pending_pings.clear()
        self._sync_status_summary()
        self.refresh_ports(preserve_selection=True, silent=True)

    def _on_disconnect(self) -> None:
        self._cancel_auto_reconnect(notify=False)
        self._esp_reset_aborted = True
        self._conn_generation += 1
        self._cancel_esp_reset_poll()
        self._esp_reset_busy = False
        was_connected = self.serial_manager.is_connected or (
            self.serial_manager.active_transport is not None
        )
        self._manual_disconnect_pending = was_connected
        self._error_disconnect_pending = False
        self._reconnect_success_port = None
        self.terminal_panel.flush_pending_display(force=True)
        self.terminal_panel.stop_timed_send()
        self.serial_manager.close()
        self._apply_disconnected_ui("已手动关闭串口", error_state=False)
        self.set_status("串口已安全关闭")

    # ---- DTR / RTS 信号线与物理串口热拔插自动重连 ----
    @property
    def is_reconnecting(self) -> bool:
        """当前是否处于物理串口热拔插自动重连等待循环中。"""
        return self._reconnecting

    def _on_dtr_change(self, state: bool) -> None:
        flag = bool(state)
        try:
            self.serial_manager.set_dtr(flag)
        except SerialOperationError as err:
            self._handle_serial_error(err, show_dialog=False)
            return
        if self.serial_manager.is_connected:
            self.set_status(f"已更新 DTR 信号线为 {'高电平 (ON)' if flag else '低电平 (OFF)'}")

    def _on_rts_change(self, state: bool) -> None:
        flag = bool(state)
        try:
            self.serial_manager.set_rts(flag)
        except SerialOperationError as err:
            self._handle_serial_error(err, show_dialog=False)
            return
        if self.serial_manager.is_connected:
            self.set_status(f"已更新 RTS 信号线为 {'高电平 (ON)' if flag else '低电平 (OFF)'}")

    def _on_esp_reset_mode_change(self, mode: str) -> None:
        mode_map = {
            "auto": "自动识别 (根据 VID/PID 切换 Classic / USB-Serial/JTAG)",
            "classic": "经典串口桥 (CH340/CP2102 双三极管 DTR/RTS)",
            "usb_jtag": "原生 USB-Serial/JTAG (ESP32-S3/C3/C5/C6/H2/P4)",
        }
        self.save_current_settings()
        self.set_status(f"ESP 复位时序已切换为：{mode_map.get(mode, mode)}")

    def _on_esp_reset(self, mode: str) -> None:
        self._run_esp_reset_action(enter_bootloader=False, mode=mode)

    def _on_esp_bootloader(self, mode: str) -> None:
        self._run_esp_reset_action(enter_bootloader=True, mode=mode)

    def _cancel_esp_reset_poll(self) -> None:
        if self._esp_reset_poll_after_id is not None:
            try:
                self.root.after_cancel(self._esp_reset_poll_after_id)
            except Exception:
                pass
            self._esp_reset_poll_after_id = None

    def _run_esp_reset_action(self, *, enter_bootloader: bool, mode: str) -> None:
        if self._closing or self._esp_reset_busy:
            return
        self._cancel_esp_reset_poll()
        start_gen = self._conn_generation
        start_transport = self.serial_manager.active_transport
        self._esp_reset_aborted = False
        self._esp_reset_busy = True
        if hasattr(self.control_panel, "set_esp_reset_busy"):
            self.control_panel.set_esp_reset_busy(True)
        action_zh = "进入 ROM 下载模式" if enter_bootloader else "硬件复位运行"
        self.set_status(f"正在执行 ESP {action_zh} 时序…")

        done_event = threading.Event()
        result: Dict[str, Any] = {"resolved": None, "err": None}

        def _finish(
            resolved_mode: Optional[EspResetMode],
            err: Optional[Exception],
        ) -> None:
            if self._closing:
                self._esp_reset_busy = False
                return
            if self._esp_reset_aborted or self._conn_generation != start_gen:
                return
            self._esp_reset_busy = False
            try:
                if not self.root.winfo_exists():
                    return
            except tk.TclError:
                return
            if hasattr(self.control_panel, "set_esp_reset_busy"):
                self.control_panel.set_esp_reset_busy(False)

            if err is None:
                if (
                    not self.serial_manager.is_connected
                    or self.serial_manager.active_transport is not start_transport
                ):
                    return
                if hasattr(self.control_panel, "sync_modem_lines"):
                    self.control_panel.sync_modem_lines(dtr=False, rts=False)
                strategy_zh = (
                    "原生 USB-Serial/JTAG"
                    if resolved_mode == EspResetMode.USB_JTAG
                    else "经典 DTR/RTS"
                )
                if enter_bootloader:
                    msg = (
                        f"已通过{strategy_zh}时序发送 ESP 进入 ROM 下载模式脉冲"
                        "（若固件需手动按键，请先按住 BOOT 再按 EN）"
                    )
                else:
                    msg = f"已通过{strategy_zh}时序完成 ESP 硬件硬复位重启应用"
                self.terminal_panel.append_system_message(msg, level="info")
                self.set_status(msg)
                return

            if isinstance(err, SerialOperationError):
                effective_mode = (
                    resolved_mode
                    or getattr(err, "resolved_reset_mode", None)
                    or normalize_esp_reset_mode(mode)
                )
                if (
                    err.kind == SerialErrorKind.DEVICE_DISCONNECTED
                    and effective_mode == EspResetMode.USB_JTAG
                ):
                    msg = "原生 USB 复位已触发设备重枚举，正等待端口重新连接…"
                    self.terminal_panel.append_system_message(msg, level="warn")
                    self.set_status(msg)
                    return
                self._handle_serial_error(err, show_dialog=True)
            else:
                wrapped = SerialOperationError(
                    SerialErrorKind.UNKNOWN,
                    "",
                    f"ESP 复位操作失败：{err}",
                    "请确认串口未被占用且目标板供电正常。",
                    raw_error=err,
                )
                self._handle_serial_error(wrapped, show_dialog=True)

        def _poll_done() -> None:
            if self._conn_generation == start_gen:
                self._esp_reset_poll_after_id = None
            if self._closing:
                self._esp_reset_busy = False
                return
            if self._esp_reset_aborted or self._conn_generation != start_gen:
                return
            try:
                if not self.root.winfo_exists():
                    self._esp_reset_busy = False
                    return
            except tk.TclError:
                self._esp_reset_busy = False
                return
            if not done_event.is_set():
                try:
                    self._esp_reset_poll_after_id = self.root.after(15, _poll_done)
                except tk.TclError:
                    self._esp_reset_busy = False
                return
            _finish(result["resolved"], result["err"])

        worker = threading.Thread(
            target=_esp_reset_worker_entry,
            args=(self.serial_manager, enter_bootloader, mode, result, done_event),
            name="esp-reset-worker",
            daemon=True,
        )
        self._esp_reset_thread = worker
        worker.start()
        try:
            self._esp_reset_poll_after_id = self.root.after(15, _poll_done)
        except tk.TclError:
            self._esp_reset_busy = False
            self._esp_reset_poll_after_id = None

    def _on_auto_reconnect_change(self, enabled: bool) -> None:
        if not enabled and self._reconnecting:
            self._cancel_auto_reconnect(notify=True)

    def _on_cancel_reconnect(self) -> None:
        self._cancel_auto_reconnect(notify=True)

    def _start_auto_reconnect(self, config: SerialConfig) -> None:
        """启动物理串口非阻塞热拔插自动重连循环（最多 MAX_RECONNECT_ATTEMPTS 次）。"""
        self._cancel_auto_reconnect(notify=False)
        self._reconnecting = True
        self._reconnect_attempt = 0
        self._reconnect_config = config
        self._reconnect_last_error = ""
        if hasattr(self.control_panel, "set_reconnecting"):
            self.control_panel.set_reconnecting(
                True,
                1,
                self.MAX_RECONNECT_ATTEMPTS,
                config.port,
            )
        self.terminal_panel.append_system_message(
            f"检测到 {config.port} 意外断开，启动热拔插自动重连（每 {self.RECONNECT_INTERVAL_MS / 1000.0:.0f}s 探测，最多 {self.MAX_RECONNECT_ATTEMPTS} 次）…",
            level="warn",
        )
        self.set_status(
            f"热拔插自动重连中: 等待 {config.port} 恢复 (1/{self.MAX_RECONNECT_ATTEMPTS})…"
        )
        self._reconnect_after_id = self.root.after(
            self.RECONNECT_INTERVAL_MS,
            self._attempt_reconnect,
        )

    def _attempt_reconnect(self) -> None:
        if self._reconnect_after_id is not None:
            try:
                self.root.after_cancel(self._reconnect_after_id)
            except Exception:
                pass
            self._reconnect_after_id = None
        if self._closing or not self._reconnecting or self._reconnect_config is None:
            return
        if self.serial_manager.is_connected:
            self._cancel_auto_reconnect(notify=False)
            return

        self._reconnect_attempt += 1
        attempt = self._reconnect_attempt
        cfg = self._reconnect_config
        if hasattr(self.control_panel, "set_reconnecting"):
            self.control_panel.set_reconnecting(
                True,
                attempt,
                self.MAX_RECONNECT_ATTEMPTS,
                cfg.port,
            )
        self.set_status(
            f"正在尝试自动重连 {cfg.port} ({attempt}/{self.MAX_RECONNECT_ATTEMPTS})…"
        )

        ports = self.serial_manager.list_ports()
        if any(p.device == cfg.port for p in ports):
            try:
                self.serial_manager.set_text_encoding(self.terminal_panel.get_encoding())
                self.serial_manager.open(cfg)
            except SerialOperationError as err:
                self._reconnect_last_error = err.message_zh
                short_reason = (
                    "端口被占用"
                    if err.kind == SerialErrorKind.PORT_IN_USE
                    else err.message_zh
                )
                if hasattr(self.control_panel, "set_reconnecting"):
                    self.control_panel.set_reconnecting(
                        True,
                        attempt,
                        self.MAX_RECONNECT_ATTEMPTS,
                        f"{cfg.port} · {short_reason}",
                    )
                self.set_status(
                    f"自动重连 {cfg.port} ({attempt}/{self.MAX_RECONNECT_ATTEMPTS}) 失败: {err.message_zh}"
                )
                self.terminal_panel.append_system_message(
                    f"自动重连 {cfg.port} 第 {attempt}/{self.MAX_RECONNECT_ATTEMPTS} 次失败: {err.message_zh}",
                    level="warn",
                )
            except Exception as exc:
                self._reconnect_last_error = str(exc)
                if hasattr(self.control_panel, "set_reconnecting"):
                    self.control_panel.set_reconnecting(
                        True,
                        attempt,
                        self.MAX_RECONNECT_ATTEMPTS,
                        f"{cfg.port} · {self._reconnect_last_error}",
                    )
                self.set_status(
                    f"自动重连 {cfg.port} ({attempt}/{self.MAX_RECONNECT_ATTEMPTS}) 失败: {self._reconnect_last_error}"
                )
                self.terminal_panel.append_system_message(
                    f"自动重连 {cfg.port} 第 {attempt}/{self.MAX_RECONNECT_ATTEMPTS} 次失败: {self._reconnect_last_error}",
                    level="warn",
                )
            else:
                self._reconnecting = False
                self._reconnect_attempt = 0
                self._reconnect_config = None
                self._reconnect_last_error = ""
                self._error_disconnect_pending = False
                self._reconnect_success_port = cfg.port
                if hasattr(self.control_panel, "set_reconnecting"):
                    self.control_panel.set_reconnecting(False)
                self.control_panel.set_ports(ports, preserve_selection=False)
                self.control_panel.select_port(cfg.port)
                success_msg = f"热拔插自动重连成功: {cfg.port}"
                self._apply_connected_ui(cfg, status_text=success_msg)
                self.terminal_panel.append_system_message(success_msg, level="info")
                return
        else:
            self._reconnect_last_error = f"未检测到端口 {cfg.port}（设备尚未插入）"
            self.set_status(
                f"正在尝试自动重连 {cfg.port} ({attempt}/{self.MAX_RECONNECT_ATTEMPTS})：等待设备插入…"
            )

        if attempt < self.MAX_RECONNECT_ATTEMPTS:
            self._reconnect_after_id = self.root.after(
                self.RECONNECT_INTERVAL_MS,
                self._attempt_reconnect,
            )
        else:
            self._reconnecting = False
            self._reconnect_attempt = 0
            self._reconnect_config = None
            if hasattr(self.control_panel, "set_reconnecting"):
                self.control_panel.set_reconnecting(False)
            reason_suffix = (
                f"：{self._reconnect_last_error}"
                if self._reconnect_last_error
                else ""
            )
            fail_msg = (
                f"自动重连 {cfg.port} 失败（已重试 {self.MAX_RECONNECT_ATTEMPTS} 次）{reason_suffix}，请检查设备后手动打开"
            )
            banner_txt = (
                f"{cfg.port} 重连失败: {self._reconnect_last_error}"
                if self._reconnect_last_error
                else f"{cfg.port} 自动重连超时，请检查设备"
            )
            self.control_panel.set_connected(
                False,
                banner_text=banner_txt,
                error_state=True,
            )
            self.terminal_panel.append_system_message(fail_msg, level="warn")
            self.set_status(fail_msg)

    def _cancel_auto_reconnect(self, *, notify: bool = False) -> None:
        if self._reconnect_after_id is not None:
            try:
                self.root.after_cancel(self._reconnect_after_id)
            except Exception:
                pass
            self._reconnect_after_id = None

        was_active = self._reconnecting
        port_name = self._reconnect_config.port if self._reconnect_config is not None else ""
        self._reconnecting = False
        self._reconnect_attempt = 0
        self._reconnect_config = None

        if was_active:
            if hasattr(self.control_panel, "set_reconnecting"):
                try:
                    self.control_panel.set_reconnecting(False)
                except tk.TclError:
                    pass
            if notify:
                msg = f"已取消 {port_name} 自动重连" if port_name else "已取消自动重连"
                try:
                    self.control_panel.set_connected(False, banner_text=msg, error_state=False)
                except tk.TclError:
                    pass
                self.terminal_panel.append_system_message(msg, level="info")
                self.set_status(msg)

    def _on_protocol_mode_change(self, mode: ProtocolMode) -> None:
        self.serial_manager.set_protocol_mode(mode)
        self._sync_status_summary()
        self.set_status(f"已切换协议解析模式为 {mode.value.upper()}")

    def _on_encoding_change(self, encoding: TextEncoding) -> None:
        self.serial_manager.set_text_encoding(encoding)
        self._sync_status_summary()

    def _on_reset_stats(self) -> None:
        self.serial_manager.reset_stats()
        self.control_panel.update_stats(self.serial_manager.get_stats())
        self.set_status("已清零流量与协议健康计数器")

    # ---- 发送与 MCU 指令回调 ----
    def _on_send_text(self, text: str, encoding: TextEncoding, append_crlf: bool) -> bool:
        try:
            self.serial_manager.send_text(text, encoding=encoding, append_crlf=append_crlf)
            return True
        except SerialOperationError as err:
            self._handle_serial_error(err, show_dialog=True)
            return False
        except ValueError as exc:
            messagebox.showwarning("文本编码失败", str(exc), parent=self.root)
            return False

    def _on_send_hex(self, hex_text: str) -> bool:
        try:
            self.serial_manager.send_hex(hex_text)
            return True
        except HexValidationError as exc:
            messagebox.showwarning("HEX 格式错误", exc.message_zh, parent=self.root)
            return False
        except SerialOperationError as err:
            self._handle_serial_error(err, show_dialog=True)
            return False

    def _on_led_action(self, action: LedAction, blink_period_ms: int) -> None:
        try:
            self.serial_manager.send_led_ctrl(action, blink_period_ms=blink_period_ms)
            extra = f" (周期 {blink_period_ms}ms)" if action == LedAction.BLINK else ""
            self.set_status(f"已下发 LED 控制指令: {action.name}{extra}")
        except SerialOperationError as err:
            self._handle_serial_error(err, show_dialog=True)

    def _on_set_rate(self, rate_hz: int) -> None:
        try:
            self.serial_manager.send_set_rate(rate_hz)
            self.set_status(f"已下发采样率指令: {rate_hz} Hz")
            self.terminal_panel.append_system_message(f"已请求下位机调整采样率为 {rate_hz} Hz")
        except SerialOperationError as err:
            self._handle_serial_error(err, show_dialog=True)

    def _on_ping(self) -> None:
        try:
            sent_t = time.time()
            ping_id = self.serial_manager.send_ping()
            self._pending_pings[ping_id] = sent_t
            if len(self._pending_pings) > 64:
                oldest = next(iter(self._pending_pings))
                self._pending_pings.pop(oldest, None)
            self.device_panel.update_ping_rtt(None)
            self.set_status(f"已发送 PING (0x{ping_id:08X})，等待下位机 PONG 响应…")
        except SerialOperationError as err:
            self._handle_serial_error(err, show_dialog=True)

    # ---- 虚拟单片机仿真与故障注入回调（鸭子类型，零反向导入） ----
    @staticmethod
    def _is_virtual_transport(transport: object) -> bool:
        return transport is not None and hasattr(transport, "inject_crc_errors")

    def _get_virtual_transport(self) -> Optional[object]:
        t = self.serial_manager.active_transport
        return t if self._is_virtual_transport(t) else None

    def _on_sim_mode_change(self, mode: str) -> None:
        vt = self._get_virtual_transport()
        if vt is None or not hasattr(vt, "set_output_mode"):
            return
        vt.set_output_mode(mode)  # type: ignore[attr-defined]
        mode_zh = {"binary": "二进制帧", "csv": "文本 CSV", "mixed": "二进制+CSV 混合流"}.get(mode, mode)
        self.terminal_panel.append_system_message(f"虚拟 MCU 输出格式已切换为：{mode_zh}")
        self.set_status(f"VIRTUAL-MCU 输出模式已切换为 {mode_zh}")

    def _on_sim_inject_crc(self, count: int) -> None:
        vt = self._get_virtual_transport()
        if vt is None or not hasattr(vt, "inject_crc_errors"):
            return
        vt.inject_crc_errors(count)  # type: ignore[attr-defined]
        self.terminal_panel.append_system_message(
            f"已向虚拟 MCU 注入 {count} 帧单比特翻转 CRC 错误，观察左侧「CRC 错帧」计数变化",
            level="warn",
        )
        self.set_status(f"已注入 {count} 个 CRC 错帧")

    def _on_sim_inject_drop(self, count: int) -> None:
        vt = self._get_virtual_transport()
        if vt is None or not hasattr(vt, "inject_frame_drops"):
            return
        vt.inject_frame_drops(count)  # type: ignore[attr-defined]
        self.terminal_panel.append_system_message(
            f"已向虚拟 MCU 注入 {count} 帧序列号跳变丢包，观察左侧「丢帧率(%)」实时更新",
            level="warn",
        )
        self.set_status(f"已注入 {count} 个模拟丢包")

    def _on_sim_inject_garble(self, num_bytes: int) -> None:
        vt = self._get_virtual_transport()
        if vt is None or not hasattr(vt, "inject_garble_burst"):
            return
        vt.inject_garble_burst(num_bytes)  # type: ignore[attr-defined]
        self.terminal_panel.append_system_message(
            f"已向虚拟 MCU 注入 {num_bytes} 字节乱码突发流，测试波特率异常监测防线",
            level="warn",
        )
        self.set_status(f"已注入 {num_bytes}B 模拟乱码流")

    def _on_sim_baud_mismatch_toggle(self, enabled: bool) -> None:
        vt = self._get_virtual_transport()
        if vt is None or not hasattr(vt, "set_baud_mismatch_simulation"):
            return
        vt.set_baud_mismatch_simulation(enabled)  # type: ignore[attr-defined]
        state_zh = "已开启持续波特率失配仿真（即将触发顶部告警条）" if enabled else "已关闭波特率失配仿真，恢复正常通信"
        self.terminal_panel.append_system_message(state_zh, level="warn" if enabled else "info")
        self.set_status(state_zh)
        if not enabled:
            self.hide_baud_warning()

    # ------------------------------------------------------------------
    # 主线程非阻塞事件轮询循环（核心防坑 3：解耦 IO 与 UI 渲染）
    # ------------------------------------------------------------------
    def _schedule_next_poll(self, work_ms: float = 0.0) -> None:
        if self._closing:
            return
        if self._poll_after_id is not None:
            try:
                self.root.after_cancel(self._poll_after_id)
            except Exception:
                pass
            self._poll_after_id = None
        if self._win_hires_timer_active and self._target_fps >= 60:
            delay_ms = max(self.POLL_INTERVAL_MS, int(round(self.HIRES_60FPS_PERIOD_MS - work_ms)))
        else:
            delay_ms = self.POLL_INTERVAL_MS
        self._poll_after_id = self.root.after(delay_ms, self._poll_loop)

    def _poll_loop(self) -> None:
        if self._poll_after_id is not None:
            try:
                self.root.after_cancel(self._poll_after_id)
            except Exception:
                pass
            self._poll_after_id = None
        if self._closing:
            return

        now = time.perf_counter()
        dt_s = max(0.0, min(0.25, now - self._last_tick_t))
        self._last_tick_t = now

        # 0. 若处于「跟随系统」主题模式，按节流周期监测 Windows 深色/浅色设置变化并自动热切换
        if (
            self._theme_mode == THEME_MODE_SYSTEM
            and (now - self._last_theme_check_t) >= self.THEME_CHECK_INTERVAL_S
        ):
            self._last_theme_check_t = now
            sys_dark = self._resolve_system_dark_mode()
            if sys_dark != THEME.is_dark:
                self.apply_live_theme(sys_dark)
                theme_zh = "深色模式" if sys_dark else "浅色模式"
                self.set_status(f"检测到 Windows 系统主题切换，已自动跟随切换为{theme_zh}")

        # 1. 批量拉取底层串口事件队列（100% 无损转发至 TerminalPanel）
        events = self.serial_manager.poll_events(max_items=self.MAX_POLL_BATCH)
        if events:
            self._process_events(events, now)

        # 1b. 若终端显示层 5 Hz 采样槽位有挂起尾部行且到达 200 ms 节拍，刷新上屏
        self.terminal_panel.flush_pending_display(force=False)

        # 2. 若处于历史 CSV 波形回放模式，推进回放时钟
        if self.waveform_canvas.is_playback_mode:
            self.waveform_canvas.tick_playback(dt_s)

        # 3. 按当前目标帧率（默认 60 FPS，可选 30 FPS）限频重绘示波器（仅当存在新数据或视图变化时重绘）
        if self.waveform_canvas.is_dirty and (now - self._last_render_t) >= self._render_min_interval_s:
            self.waveform_canvas.render_frame()
            self._last_render_t = now

        # 4. 限频 ~6 Hz 刷新流量统计和 4 通道数字表盘（数字清晰稳定不闪烁）
        if (now - self._last_stats_t) >= self.STATS_INTERVAL_S:
            self._last_stats_t = now
            self.control_panel.update_stats(self.serial_manager.get_stats())
            if self._sensor_ui_dirty and self._latest_sensor_sample is not None:
                self.device_panel.update_sensor_sample(self._latest_sensor_sample)
                self._sensor_ui_dirty = False

        work_ms = (time.perf_counter() - now) * 1000.0
        self._schedule_next_poll(work_ms)

    def _process_events(self, events: List[SerialEvent], now_perf: float = 0.0) -> None:
        del now_perf
        log_batch: List[LogRecord] = []
        sensor_batch: List[SensorSample] = []

        def _flush_logs() -> None:
            if log_batch:
                self.terminal_panel.append_records(log_batch)
                log_batch.clear()

        for ev in events:
            if ev.session_id != self.serial_manager.session_id:
                continue
            kind = ev.kind
            payload = ev.payload

            if kind in (EventKind.TX_RAW, EventKind.RX_RAW) and isinstance(payload, LogRecord):
                # 100% 无损传递全部 TX/RX 记录至 TerminalPanel（5 Hz 限频仅在终端显示层发生）
                log_batch.append(payload)
                if kind == EventKind.RX_RAW:
                    notices = self._esp_log_detector.feed_bytes(
                        payload.raw_bytes,
                        now_s=ev.timestamp_s,
                    )
                    if notices:
                        _flush_logs()
                        for notice in notices:
                            self.terminal_panel.append_system_message(
                                notice.message_zh,
                                level=notice.level,
                                timestamp_s=ev.timestamp_s,
                            )
                            self.set_status(notice.message_zh)

            elif kind == EventKind.FRAME and isinstance(payload, ParsedFrame):
                if payload.frame_type == FrameType.RSP_PONG and payload.ping_id is not None:
                    _flush_logs()
                self._handle_parsed_frame(payload, sensor_batch, timestamp_s=ev.timestamp_s)

            elif kind == EventKind.CONNECTED:
                _flush_logs()
                cfg = payload if isinstance(payload, SerialConfig) else self.serial_manager.current_config
                port_name = cfg.port if cfg else ""
                if self._reconnect_success_port and self._reconnect_success_port == port_name:
                    self._reconnect_success_port = None
                    self._apply_connected_ui(cfg, status_text=f"热拔插自动重连成功: {port_name}")
                else:
                    self._apply_connected_ui(cfg)
                    self.terminal_panel.append_system_message(
                        f"串口已连接: {port_name}",
                        timestamp_s=ev.timestamp_s,
                    )

            elif kind == EventKind.DISCONNECTED:
                _flush_logs()
                self.terminal_panel.flush_pending_display(force=True)
                if self._manual_disconnect_pending:
                    self._manual_disconnect_pending = False
                    self.terminal_panel.append_system_message(
                        "串口已手动关闭",
                        timestamp_s=ev.timestamp_s,
                    )
                elif self._reconnecting or self._error_disconnect_pending:
                    self._error_disconnect_pending = False
                    self.terminal_panel.append_system_message(
                        "串口连接已断开",
                        timestamp_s=ev.timestamp_s,
                    )
                else:
                    if not self.serial_manager.is_connected:
                        self._apply_disconnected_ui("串口已断开", error_state=False)
                    self.terminal_panel.append_system_message(
                        "串口连接已断开",
                        timestamp_s=ev.timestamp_s,
                    )

            elif kind == EventKind.BAUD_WARNING and isinstance(payload, BaudWarning):
                _flush_logs()
                self.show_baud_warning(payload, timestamp_s=ev.timestamp_s)

            elif kind == EventKind.ERROR and isinstance(payload, SerialOperationError):
                _flush_logs()
                self._handle_serial_error(payload, show_dialog=True, timestamp_s=ev.timestamp_s)

        _flush_logs()

        if sensor_batch:
            self.waveform_canvas.append_samples(sensor_batch)
            self._latest_sensor_sample = sensor_batch[-1]
            self._sensor_ui_dirty = True

    def _handle_parsed_frame(
        self,
        frame: ParsedFrame,
        sensor_batch: List[SensorSample],
        *,
        timestamp_s: Optional[float] = None,
    ) -> None:
        ft = frame.frame_type
        if ft in (FrameType.DATA_SENSOR_4CH, FrameType.CSV_SENSOR_4CH) and frame.sensor is not None:
            sensor_batch.append(frame.sensor)

        elif ft == FrameType.RSP_LED_STATE and frame.led_state is not None:
            self.device_panel.update_led_state(frame.led_state)

        elif ft == FrameType.RSP_PONG and frame.ping_id is not None:
            sys_ts = frame.timestamp_s if timestamp_s is None else timestamp_s
            sent_t = self._pending_pings.pop(frame.ping_id, None)
            if sent_t is not None:
                rtt_ms = max(0.0, (frame.timestamp_s - sent_t) * 1000.0)
                self.device_panel.update_ping_rtt(rtt_ms, frame.ping_id)
                self.terminal_panel.append_system_message(
                    f"收到 PONG (0x{frame.ping_id:08X})，实测往返延迟 RTT = {rtt_ms:.2f} ms",
                    timestamp_s=sys_ts,
                )
                self.set_status(f"PING 连通正常，RTT = {rtt_ms:.2f} ms")
            else:
                self.terminal_panel.append_system_message(
                    f"收到 PONG 回复 (0x{frame.ping_id:08X})",
                    timestamp_s=sys_ts,
                )

    def _handle_serial_error(
        self,
        err: SerialOperationError,
        *,
        show_dialog: bool,
        timestamp_s: Optional[float] = None,
    ) -> None:
        """统一处理串口打开失败、占用与热拔插断线异常（防坑 1：友好弹窗绝不闪退，支持物理口自动重连）。"""
        if err.kind == SerialErrorKind.DEVICE_DISCONNECTED and self._reconnecting:
            return
        if err.kind != SerialErrorKind.WRITE_TIMEOUT:
            self.terminal_panel.stop_timed_send()
        detail = err.message_zh
        if err.suggestion_zh:
            detail = f"{detail}\n\n排查建议：{err.suggestion_zh}"

        self.terminal_panel.append_system_message(
            f"串口异常 ({err.port}): {err.message_zh}",
            level="error",
            timestamp_s=timestamp_s,
        )
        self.set_status(f"错误 · {err.message_zh}")

        auto_reconnect_started = False
        if err.kind == SerialErrorKind.DEVICE_DISCONNECTED:
            self._error_disconnect_pending = True
            reconnect_cfg = self._last_connected_config
            auto_reconnect_enabled = (
                bool(self.control_panel.get_auto_reconnect())
                if hasattr(self.control_panel, "get_auto_reconnect")
                else False
            )
            can_reconnect = (
                not self._closing
                and not self._manual_disconnect_pending
                and not self._reconnecting
                and not self._last_connected_is_virtual
                and err.port != VIRTUAL_MCU_PORT
                and auto_reconnect_enabled
                and reconnect_cfg is not None
                and reconnect_cfg.port == err.port
            )
            self._apply_disconnected_ui(err.message_zh, error_state=True)
            if can_reconnect and reconnect_cfg is not None:
                self._start_auto_reconnect(reconnect_cfg)
                auto_reconnect_started = True
        elif err.kind != SerialErrorKind.WRITE_TIMEOUT and not self.serial_manager.is_connected:
            self._apply_disconnected_ui(err.message_zh, error_state=True)

        timed_send_active = bool(
            getattr(self.terminal_panel, "_timer_var", None) is not None
            and self.terminal_panel._timer_var.get()
        )
        suppress_timeout_dialog = (
            err.kind == SerialErrorKind.WRITE_TIMEOUT and timed_send_active
        )

        now = time.perf_counter()
        if (
            show_dialog
            and not auto_reconnect_started
            and not suppress_timeout_dialog
            and (now - self._last_error_dialog_t) > 1.0
        ):
            self._last_error_dialog_t = now
            self.root.after(10, lambda d=detail: self._show_error_dialog_async(d))

    def _show_error_dialog_async(self, detail: str) -> None:
        """在主循环当前 tick 结束后异步弹出错误对话框，避免阻塞事件队列排空与状态清理。"""
        if not self._closing:
            messagebox.showerror("串口操作失败 / 设备异常", detail, parent=self.root)

    # ------------------------------------------------------------------
    # 优雅退出与资源释放
    # ------------------------------------------------------------------
    def close(self) -> None:
        """停止所有定时器、结束流式波形录制、持久化用户配置、关闭底层串口读线程并销毁窗口。"""
        if self._closing:
            return
        self._closing = True
        self._esp_reset_aborted = True
        self._conn_generation += 1

        self._cancel_auto_reconnect(notify=False)
        self._cancel_esp_reset_poll()
        self._cancel_sash_idle()

        if self._quick_sim_after_id is not None:
            try:
                self.root.after_cancel(self._quick_sim_after_id)
            except Exception:
                pass
            self._quick_sim_after_id = None

        if self._poll_after_id is not None:
            try:
                self.root.after_cancel(self._poll_after_id)
            except Exception:
                pass
            self._poll_after_id = None

        self._set_windows_hires_timer(False)

        # 安全关闭流式落盘波形录制，确保文件缓冲完整 flush 并关闭
        try:
            if hasattr(self, "waveform_canvas") and self.waveform_canvas.is_disk_recording:
                self.waveform_canvas.stop_disk_recording()
        except Exception:
            pass

        # 在销毁任何 Tk 控件之前持久化当前会话配置
        self.save_current_settings()

        try:
            self.terminal_panel.stop_timed_send()
            self.terminal_panel.hide_tooltips()
        except Exception:
            pass

        if self._docked_terminal is not self.terminal_panel:
            try:
                self._docked_terminal.stop_timed_send()
                self._docked_terminal.hide_tooltips()
            except Exception:
                pass

        if self._floating_win is not None:
            try:
                if self._floating_win.winfo_exists():
                    self._floating_win.destroy()
            except Exception:
                pass
            self._floating_win = None
            self._floating_terminal = None

        try:
            self.serial_manager.close()
        except Exception:
            pass

        reset_thread = self._esp_reset_thread
        self._esp_reset_thread = None
        if reset_thread is not None and reset_thread is not threading.current_thread():
            try:
                reset_thread.join(timeout=0.5)
            except Exception:
                pass

        try:
            self.root.destroy()
        except Exception:
            pass
        gc.collect()
