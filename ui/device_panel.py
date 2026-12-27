"""MCU 闭环控制面板、4 通道数字遥测仪表与内置虚拟单片机故障注入台（Anthropic 暖象牙风 + 高 DPI 适配）。

负责三大功能区：
1. LED 闭环控制 + 采样率下发 + PING 往返延迟 (RTT) 测距；
   LED 指示灯状态严格由下位机回传的 `RSP_LED_STATE (0x81)` 驱动，实现真闭环验证。
2. 4 通道传感器实时数字表盘（温度 ℃、电压 V、转速 RPM、自定义 CH4），配色与示波器一致。
3. 零硬件虚拟单片机 (`VIRTUAL-MCU`) 控制与避坑答辩演示台：
   支持实时切换二进制/CSV/混合流输出，以及一键注入 CRC 错帧、丢包、乱码突发和波特率失配仿真。
"""

from __future__ import annotations

import math
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from core.models import (
    DEFAULT_CHANNEL_NAMES,
    DEFAULT_CHANNEL_UNITS,
    LedAction,
    LedMode,
    LedState,
    SensorSample,
)
from core.settings import ChannelThreshold
from ui.theme import (
    FONTS,
    SectionCard,
    StatusLed,
    THEME,
    apply_window_titlebar_theme,
    dp,
)


def _fmt_bound(value: Optional[float]) -> str:
    """将可选浮点阈值格式化为紧凑展示字符串。"""
    if value is None or not math.isfinite(value):
        return ""
    return f"{value:g}"


def _parse_threshold_input(raw: str, ch_label: str, bound_name: str) -> Optional[float]:
    """校验并解析用户输入的单侧阈值文本；留空返回 None，非法文本抛出中文 ValueError。"""
    text = raw.strip()
    if not text:
        return None
    try:
        val = float(text)
    except ValueError as exc:
        raise ValueError(
            f"通道「{ch_label}」的{bound_name}「{text}」不是有效数字，请重新输入或留空。"
        ) from exc
    if not math.isfinite(val):
        raise ValueError(
            f"通道「{ch_label}」的{bound_name}必须为有限实数（不能为 NaN 或 Inf）。"
        )
    return val


def _fmt_telemetry(value: float, unit: str) -> str:
    if not math.isfinite(value):
        return "--"
    av = abs(value)
    if av >= 1000.0:
        num = f"{value:.1f}"
    elif av >= 10.0:
        num = f"{value:.2f}"
    else:
        num = f"{value:.3f}"
    return f"{num} {unit}".strip()


class DevicePanel(ttk.Frame):
    """左侧 MCU 闭环控制 + 4 通道传感器遥测 + 虚拟 MCU 仿真控制面板。"""

    RATE_CHOICES: Tuple[str, ...] = ("10", "20", "50", "100", "200")
    SIM_MODES: Tuple[Tuple[str, str], ...] = (
        ("二进制帧", "binary"),
        ("CSV文本", "csv"),
        ("混合流", "mixed"),
    )
    RECOMMENDED_THRESHOLDS: Tuple[Tuple[float, float], ...] = (
        (15.0, 28.0),
        (3.15, 3.45),
        (900.0, 1450.0),
        (-2.5, 2.5),
    )

    def __init__(
        self,
        master: tk.Misc,
        *,
        on_led_action: Callable[[LedAction, int], None],
        on_set_rate: Callable[[int], None],
        on_ping: Callable[[], None],
        on_sim_mode_change: Callable[[str], None],
        on_sim_inject_crc: Callable[[int], None],
        on_sim_inject_drop: Callable[[int], None],
        on_sim_inject_garble: Callable[[int], None],
        on_sim_baud_mismatch_toggle: Callable[[bool], None],
        on_threshold_alarm: Optional[Callable[[List[str]], None]] = None,
        on_thresholds_changed: Optional[Callable[[List[Dict[str, Any]]], None]] = None,
    ) -> None:
        super().__init__(master, style="TFrame")

        self._on_led_action = on_led_action
        self._on_set_rate = on_set_rate
        self._on_ping = on_ping
        self._on_sim_mode_change = on_sim_mode_change
        self._on_sim_inject_crc = on_sim_inject_crc
        self._on_sim_inject_drop = on_sim_inject_drop
        self._on_sim_inject_garble = on_sim_inject_garble
        self._on_sim_baud_mismatch_toggle = on_sim_baud_mismatch_toggle
        self._on_threshold_alarm = on_threshold_alarm
        self._on_thresholds_changed = on_thresholds_changed

        self._connected: bool = False
        self._is_virtual: bool = False
        self._last_led_state: Optional[LedState] = None
        self._has_ping_rtt: bool = False
        self._last_rtt_ms: Optional[float] = None
        self._last_ping_id: Optional[int] = None
        self._mcu_widgets: List[tk.Widget] = []
        self._sim_widgets: List[tk.Widget] = []
        self._sim_mode_label_to_key = {lbl: key for lbl, key in self.SIM_MODES}
        self._sim_mode_key_to_label = {key: lbl for lbl, key in self.SIM_MODES}

        # 4 通道越限告警阈值与当前告警态
        self._thresholds: List[Dict[str, Any]] = [
            ChannelThreshold().to_dict() for _ in range(4)
        ]
        self._channel_alarm_states: List[Optional[str]] = [None, None, None, None]
        self._active_alarms: List[str] = []
        self._last_sample: Optional[SensorSample] = None
        self._threshold_dialog: Optional[tk.Toplevel] = None
        self._threshold_dialog_refs: Optional[Dict[str, Any]] = None

        self.grid_columnconfigure(0, weight=1)
        self._build_mcu_control_card()
        self._build_telemetry_card()
        self._build_virtual_sim_card()

        self.set_connection_state(False, False)

    # ------------------------------------------------------------------
    # 卡片 1：MCU LED 闭环控制 + 采样率 + PING RTT
    # ------------------------------------------------------------------
    def _build_mcu_control_card(self) -> None:
        card = SectionCard(
            self,
            "MCU 闭环控制",
            accent_color=THEME.sky,
            eyebrow="CONTROL",
        )
        self._mcu_card = card
        card.grid(row=0, column=0, sticky="ew", pady=(0, dp(10)))
        body = card.body
        body.grid_columnconfigure(0, weight=1)

        # LED 回执状态条（由下位机 RSP_LED_STATE 驱动）
        self._led_bar = tk.Frame(
            body,
            bg=THEME.bg_input,
            highlightbackground=THEME.border,
            highlightthickness=1,
            padx=dp(10),
            pady=dp(7),
        )
        self._led_bar.grid(row=0, column=0, sticky="ew", pady=(0, dp(9)))

        self._led_lamp = StatusLed(
            self._led_bar,
            size=18,
            bg=THEME.bg_input,
            initial_color=THEME.led_off,
        )
        self._led_lamp.pack(side=tk.LEFT, padx=(0, dp(8)))

        self._led_state_lbl = tk.Label(
            self._led_bar,
            text="LED 闭环回执: 未知 (未连接)",
            bg=THEME.bg_input,
            fg=THEME.text_muted,
            font=FONTS.ui_medium,
            anchor="w",
        )
        self._led_state_lbl.pack(side=tk.LEFT, fill=tk.X, expand=True)

        # 4 个均宽 LED 控制按钮（uniform 防止高缩放裁切）
        btn_row = ttk.Frame(body, style="Card.TFrame")
        btn_row.grid(row=1, column=0, sticky="ew", pady=(0, dp(9)))
        for col in range(4):
            btn_row.grid_columnconfigure(col, weight=1, uniform="led_btn")

        b_on = ttk.Button(
            btn_row,
            text="开灯",
            style="Success.TButton",
            command=lambda: self._emit_led(LedAction.ON),
        )
        b_off = ttk.Button(
            btn_row,
            text="关灯",
            style="TButton",
            command=lambda: self._emit_led(LedAction.OFF),
        )
        b_tog = ttk.Button(
            btn_row,
            text="翻转",
            style="Primary.TButton",
            command=lambda: self._emit_led(LedAction.TOGGLE),
        )
        b_blk = ttk.Button(
            btn_row,
            text="闪烁",
            style="Warning.TButton",
            command=lambda: self._emit_led(LedAction.BLINK),
        )
        b_on.grid(row=0, column=0, sticky="ew", padx=(0, dp(3)))
        b_off.grid(row=0, column=1, sticky="ew", padx=dp(3))
        b_tog.grid(row=0, column=2, sticky="ew", padx=dp(3))
        b_blk.grid(row=0, column=3, sticky="ew", padx=(dp(3), 0))
        self._mcu_widgets.extend([b_on, b_off, b_tog, b_blk])

        # 参数行（拆分为 2 行清晰表单，避免 200% DPI 水平拥挤）
        param_grid = ttk.Frame(body, style="Card.TFrame")
        param_grid.grid(row=2, column=0, sticky="ew", pady=(0, dp(8)))
        param_grid.grid_columnconfigure(1, weight=1)

        # 闪烁周期行
        ttk.Label(param_grid, text="闪烁周期", style="CardMuted.TLabel").grid(
            row=0, column=0, sticky="w", padx=(0, dp(8)), pady=dp(3),
        )
        blink_box = ttk.Frame(param_grid, style="Card.TFrame")
        blink_box.grid(row=0, column=1, columnspan=2, sticky="ew", pady=dp(3))

        self._blink_ms_var = tk.StringVar(value="500")
        self._blink_spin = ttk.Spinbox(
            blink_box,
            from_=50,
            to=2550,
            increment=50,
            textvariable=self._blink_ms_var,
            width=7,
            font=FONTS.ui,
        )
        self._blink_spin.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Label(blink_box, text="ms", style="CardMuted.TLabel").pack(side=tk.LEFT, padx=(dp(6), 0))

        # 采样率行
        ttk.Label(param_grid, text="采样率", style="CardMuted.TLabel").grid(
            row=1, column=0, sticky="w", padx=(0, dp(8)), pady=dp(3),
        )
        rate_box = ttk.Frame(param_grid, style="Card.TFrame")
        rate_box.grid(row=1, column=1, sticky="ew", pady=dp(3))

        self._rate_var = tk.StringVar(value="50")
        self._rate_combo = ttk.Combobox(
            rate_box,
            textvariable=self._rate_var,
            values=list(self.RATE_CHOICES),
            state="readonly",
            width=6,
            font=FONTS.ui,
        )
        self._rate_combo.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Label(rate_box, text="Hz", style="CardMuted.TLabel").pack(side=tk.LEFT, padx=(dp(6), dp(6)))

        self._rate_btn = ttk.Button(
            param_grid,
            text="下发",
            style="Tool.TButton",
            command=self._handle_set_rate,
        )
        self._rate_btn.grid(row=1, column=2, sticky="e", pady=dp(3))
        self._mcu_widgets.extend([self._blink_spin, self._rate_combo, self._rate_btn])

        # 发丝分割线
        self._mcu_divider = tk.Frame(body, bg=THEME.border_faint, height=1)
        self._mcu_divider.grid(row=3, column=0, sticky="ew", pady=(0, dp(8)))

        # PING 连通测试与 RTT 显示行
        ping_row = ttk.Frame(body, style="Card.TFrame")
        ping_row.grid(row=4, column=0, sticky="ew")

        self._ping_btn = ttk.Button(
            ping_row,
            text="PING 连通测距",
            style="Tool.TButton",
            command=self._on_ping,
        )
        self._ping_btn.pack(side=tk.LEFT)
        self._mcu_widgets.append(self._ping_btn)

        self._rtt_lbl = ttk.Label(
            ping_row,
            text="RTT: -- ms",
            style="CardMono.TLabel",
            foreground=THEME.text_muted,
        )
        self._rtt_lbl.pack(side=tk.RIGHT)

    # ------------------------------------------------------------------
    # 卡片 2：4 通道传感器实时数字遥测
    # ------------------------------------------------------------------
    def _build_telemetry_card(self) -> None:
        card = SectionCard(
            self,
            "四通道实时遥测",
            accent_color=THEME.accent,
            eyebrow="",
        )
        self._telemetry_card = card
        self._threshold_btn = ttk.Button(
            card.header,
            text="阈值告警",
            style="Tool.TButton",
            command=self.open_threshold_dialog,
        )
        self._threshold_btn.pack(side=tk.RIGHT)
        card.grid(row=1, column=0, sticky="ew", pady=(0, dp(10)))
        body = card.body
        body.grid_columnconfigure(0, weight=1, uniform="kpi_col")
        body.grid_columnconfigure(1, weight=1, uniform="kpi_col")

        self._kpi_tiles: List[tk.Frame] = []
        self._kpi_bars: List[tk.Frame] = []
        self._kpi_inners: List[tk.Frame] = []
        self._kpi_title_labels: List[tk.Label] = []
        self._kpi_labels: List[tk.Label] = []
        for idx in range(4):
            r = idx // 2
            c = idx % 2
            col_hex = THEME.channel_colors[idx]

            tile = tk.Frame(
                body,
                bg=THEME.bg_input,
                highlightbackground=THEME.border_faint,
                highlightthickness=1,
            )
            tile.grid(
                row=r,
                column=c,
                sticky="ew",
                padx=(0 if c == 0 else dp(4), dp(4) if c == 0 else 0),
                pady=dp(3),
            )
            self._kpi_tiles.append(tile)

            # 顶部通道主题色条
            top_bar = tk.Frame(tile, bg=col_hex, height=dp(3))
            top_bar.pack(fill=tk.X)
            self._kpi_bars.append(top_bar)

            inner = tk.Frame(tile, bg=THEME.bg_input, padx=dp(9), pady=dp(6))
            inner.pack(fill=tk.BOTH, expand=True)
            self._kpi_inners.append(inner)

            t_lbl = tk.Label(
                inner,
                text=f"CH{idx + 1} · {DEFAULT_CHANNEL_NAMES[idx]}",
                bg=THEME.bg_input,
                fg=THEME.text_muted,
                font=FONTS.small,
                anchor="w",
            )
            t_lbl.pack(fill=tk.X)
            self._kpi_title_labels.append(t_lbl)

            val_lbl = tk.Label(
                inner,
                text="--",
                bg=THEME.bg_input,
                fg=THEME.text_primary,
                font=FONTS.kpi,
                anchor="w",
            )
            val_lbl.pack(fill=tk.X, pady=(dp(2), 0))
            self._kpi_labels.append(val_lbl)

        self._source_lbl = ttk.Label(
            body,
            text="数据来源: 等待传感器上报…",
            style="CardMuted.TLabel",
            font=FONTS.small,
        )
        self._source_lbl.grid(row=2, column=0, columnspan=2, sticky="w", pady=(dp(6), 0))

    # ------------------------------------------------------------------
    # 卡片 3：虚拟单片机仿真与故障注入控制台（答辩现场一键演示避坑防护）
    # ------------------------------------------------------------------
    def _build_virtual_sim_card(self) -> None:
        card = SectionCard(
            self,
            "虚拟 MCU 故障仿真",
            accent_color=THEME.purple,
            eyebrow="VIRTUAL",
        )
        self._sim_card = card
        card.grid(row=2, column=0, sticky="ew", pady=(0, dp(4)))
        body = card.body
        body.grid_columnconfigure(0, weight=1, uniform="sim_col")
        body.grid_columnconfigure(1, weight=1, uniform="sim_col")

        self._sim_hint_lbl = ttk.Label(
            body,
            text="连接 VIRTUAL-MCU 后可在线切换流格式与注入故障",
            style="CardMuted.TLabel",
            font=FONTS.small,
            wraplength=dp(332),
        )
        self._sim_hint_lbl.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, dp(8)))

        # 流格式切换行
        mode_row = ttk.Frame(body, style="Card.TFrame")
        mode_row.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, dp(8)))

        ttk.Label(mode_row, text="下位机输出", style="Card.TLabel").pack(side=tk.LEFT, padx=(0, dp(8)))
        self._sim_mode_var = tk.StringVar(value=self.SIM_MODES[0][0])
        self._sim_mode_combo = ttk.Combobox(
            mode_row,
            textvariable=self._sim_mode_var,
            values=[lbl for lbl, _ in self.SIM_MODES],
            state="readonly",
            font=FONTS.small,
        )
        self._sim_mode_combo.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self._sim_mode_combo.bind("<<ComboboxSelected>>", self._handle_sim_mode_selected)
        self._sim_widgets.append(self._sim_mode_combo)

        # 故障注入按钮 2×2 网格
        b_crc = ttk.Button(
            body,
            text="注入 CRC 错帧",
            style="Fault.TButton",
            command=lambda: self._on_sim_inject_crc(1),
        )
        b_drop = ttk.Button(
            body,
            text="注入丢包 (×3)",
            style="Fault.TButton",
            command=lambda: self._on_sim_inject_drop(3),
        )
        b_garble = ttk.Button(
            body,
            text="注入乱码突发",
            style="Fault.TButton",
            command=lambda: self._on_sim_inject_garble(128),
        )
        b_crc.grid(row=2, column=0, sticky="ew", padx=(0, dp(4)), pady=dp(3))
        b_drop.grid(row=2, column=1, sticky="ew", padx=(dp(4), 0), pady=dp(3))
        b_garble.grid(row=3, column=0, sticky="ew", padx=(0, dp(4)), pady=dp(3))

        self._baud_sim_var = tk.BooleanVar(value=False)
        self._baud_sim_chk = ttk.Checkbutton(
            body,
            text="波特率失配仿真",
            variable=self._baud_sim_var,
            style="Card.TCheckbutton",
            command=self._handle_baud_sim_toggle,
        )
        self._baud_sim_chk.grid(row=3, column=1, sticky="w", padx=(dp(4), 0), pady=dp(3))

        self._sim_widgets.extend([b_crc, b_drop, b_garble, self._baud_sim_chk])

    # ------------------------------------------------------------------
    # 公开状态更新接口
    # ------------------------------------------------------------------
    def set_connection_state(self, connected: bool, is_virtual: bool = False) -> None:
        """根据串口连接状态和设备类型（物理/虚拟）切换控件可用状态。"""
        self._connected = bool(connected)
        self._is_virtual = bool(connected and is_virtual)

        mcu_state = "normal" if self._connected else "disabled"
        for widget in self._mcu_widgets:
            if isinstance(widget, ttk.Combobox):
                widget.configure(state="readonly" if self._connected else "disabled")
            else:
                widget.configure(state=mcu_state)

        sim_state = "normal" if self._is_virtual else "disabled"
        for widget in self._sim_widgets:
            if isinstance(widget, ttk.Combobox):
                widget.configure(state="readonly" if self._is_virtual else "disabled")
            else:
                widget.configure(state=sim_state)

        if self._is_virtual:
            self._sim_hint_lbl.configure(
                text="● VIRTUAL-MCU 已在线：可实时切换流格式或触发避坑测试",
                foreground=THEME.purple_text,
            )
        elif self._connected:
            self._sim_hint_lbl.configure(
                text="当前为物理串口模式，虚拟仿真故障注入已自动锁定",
                foreground=THEME.text_muted,
            )
        else:
            self._sim_hint_lbl.configure(
                text="连接 VIRTUAL-MCU 后可在线切换流格式与注入故障",
                foreground=THEME.text_muted,
            )
            self._baud_sim_var.set(False)
            self._last_led_state = None
            self._has_ping_rtt = False
            self._last_rtt_ms = None
            self._last_ping_id = None
            self._set_led_strip_style(THEME.bg_input, THEME.border)
            self._led_lamp.set_color(THEME.led_off, lit=False)
            self._led_state_lbl.configure(text="LED 闭环回执: 未知 (未连接)", fg=THEME.text_muted)
            self._rtt_lbl.configure(text="RTT: -- ms", foreground=THEME.text_muted)
            self.reset_telemetry()

    def _set_led_strip_style(self, bg_col: str, border_col: str) -> None:
        self._led_bar.configure(bg=bg_col, highlightbackground=border_col)
        self._led_lamp.configure(bg=bg_col)
        self._led_state_lbl.configure(bg=bg_col)

    def update_led_state(self, state: LedState) -> None:
        """根据下位机回传的 RSP_LED_STATE 刷新 LED 发光状态与模式文字。"""
        self._last_led_state = state
        if state.mode == LedMode.BLINK:
            self._set_led_strip_style(THEME.warning_bg, THEME.warning_border)
            if state.led_on:
                self._led_lamp.set_color(THEME.success, lit=True, ring_color=THEME.accent)
                self._led_state_lbl.configure(text="LED 状态: 闪烁中 (BLINK · 亮)", fg=THEME.warning)
            else:
                self._led_lamp.set_color(THEME.led_off, lit=False, ring_color=THEME.accent)
                self._led_state_lbl.configure(text="LED 状态: 闪烁中 (BLINK · 灭)", fg=THEME.warning)
        elif state.led_on or state.mode == LedMode.ON:
            self._set_led_strip_style(THEME.success_surface, THEME.success)
            self._led_lamp.set_color(THEME.success, lit=True)
            self._led_state_lbl.configure(text="LED 状态: 点亮 (ON)", fg=THEME.success_text)
        else:
            self._set_led_strip_style(THEME.bg_input, THEME.border)
            self._led_lamp.set_color(THEME.led_off, lit=False)
            self._led_state_lbl.configure(text="LED 状态: 熄灭 (OFF)", fg=THEME.text_secondary)

    def update_sensor_sample(self, sample: SensorSample) -> None:
        """刷新 4 通道数字表盘读数、越限告警高亮与数据来源摘要。"""
        self._last_sample = sample
        self._evaluate_and_render_sample(sample)

        if sample.source == "binary":
            seq_txt = f" #{sample.seq}" if sample.seq is not None else ""
            src = f"来源: 二进制帧{seq_txt}"
        elif sample.source == "csv":
            src = "来源: 兼容文本 CSV"
        else:
            src = f"来源: {sample.source}"
        self._source_lbl.configure(text=src)

    def get_thresholds(self) -> List[Dict[str, Any]]:
        """返回 4 通道告警阈值配置的深拷贝列表。"""
        return [ChannelThreshold.from_dict(item).to_dict() for item in self._thresholds]

    def set_thresholds(self, thresholds: Sequence[Dict[str, Any]]) -> None:
        """批量应用 4 通道告警阈值配置并同步刷新表盘告警状态。"""
        items = list(thresholds) if thresholds is not None else []
        sanitized: List[Dict[str, Any]] = []
        for idx in range(4):
            if idx < len(items):
                sanitized.append(ChannelThreshold.from_dict(items[idx]).to_dict())
            else:
                sanitized.append(ChannelThreshold().to_dict())
        self._thresholds = sanitized
        self._update_threshold_btn_label()

        if self._last_sample is not None:
            self._evaluate_and_render_sample(self._last_sample)
        else:
            for idx in range(4):
                self._channel_alarm_states[idx] = None
                self._apply_kpi_tile_style(idx, is_alarm=False)
            if self._active_alarms:
                self._active_alarms = []
                if self._on_threshold_alarm is not None:
                    self._on_threshold_alarm([])

    def open_threshold_dialog(self) -> None:
        """弹出 Anthropic 双主题模态对话框，配置 4 通道上下限越限告警阈值。"""
        if self._threshold_dialog is not None:
            try:
                if self._threshold_dialog.winfo_exists():
                    self._threshold_dialog.lift()
                    self._threshold_dialog.focus_force()
                    return
            except tk.TclError:
                pass
            self._threshold_dialog = None

        parent_win = self.winfo_toplevel()
        dlg = tk.Toplevel(parent_win)
        dlg.title("四通道阈值告警设置")
        dlg.configure(bg=THEME.bg_root)
        dlg.transient(parent_win)
        dlg.resizable(False, False)
        self._threshold_dialog = dlg
        apply_window_titlebar_theme(dlg, THEME.is_dark)

        outer = tk.Frame(dlg, bg=THEME.bg_root, padx=dp(16), pady=dp(14))
        outer.pack(fill=tk.BOTH, expand=True)

        # 标题与说明
        title_lbl = tk.Label(
            outer,
            text="四通道越限告警阈值",
            bg=THEME.bg_root,
            fg=THEME.text_primary,
            font=FONTS.header,
            anchor="w",
        )
        title_lbl.pack(fill=tk.X)

        subtitle_lbl = tk.Label(
            outer,
            text="启用后实时监测每路传感器读数，越限时表盘与状态栏同步珊瑚红高亮告警。",
            bg=THEME.bg_root,
            fg=THEME.text_muted,
            font=FONTS.small,
            anchor="w",
            justify=tk.LEFT,
        )
        subtitle_lbl.pack(fill=tk.X, pady=(dp(3), dp(10)))

        # 4 行配置表格卡片
        card = tk.Frame(
            outer,
            bg=THEME.bg_card,
            highlightbackground=THEME.border,
            highlightcolor=THEME.border,
            highlightthickness=1,
            padx=dp(12),
            pady=dp(10),
        )
        card.pack(fill=tk.BOTH, expand=True)
        card.grid_columnconfigure(0, weight=1)
        card.grid_columnconfigure(2, weight=1)
        card.grid_columnconfigure(3, weight=1)

        headers = [
            (0, "通道", "w", "w"),
            (1, "启用", "", "center"),
            (2, "下限 (留空不限)", "w", "w"),
            (3, "上限 (留空不限)", "w", "w"),
        ]
        header_labels: List[tk.Label] = []
        for col, text, sticky, anchor in headers:
            h_lbl = tk.Label(
                card,
                text=text,
                bg=THEME.bg_card,
                fg=THEME.text_secondary,
                font=FONTS.ui_medium,
                anchor=anchor,
            )
            h_lbl.grid(
                row=0,
                column=col,
                sticky=sticky,
                padx=(0 if col == 0 else dp(8), 0),
                pady=(0, dp(6)),
            )
            header_labels.append(h_lbl)

        divider = tk.Frame(card, bg=THEME.border_faint, height=1)
        divider.grid(
            row=1, column=0, columnspan=4, sticky="ew", pady=(0, dp(6)),
        )

        row_vars: List[Tuple[tk.BooleanVar, tk.StringVar, tk.StringVar]] = []
        row_theme_refs: List[Tuple[tk.Frame, tk.Canvas, int, tk.Label]] = []
        dot_sz = dp(8)
        for idx in range(4):
            rule = self._thresholds[idx]
            en_var = tk.BooleanVar(value=bool(rule.get("enabled", False)))
            low_var = tk.StringVar(value=_fmt_bound(rule.get("low")))
            high_var = tk.StringVar(value=_fmt_bound(rule.get("high")))
            row_vars.append((en_var, low_var, high_var))

            grid_r = idx + 2
            ch_cell = tk.Frame(card, bg=THEME.bg_card)
            ch_cell.grid(row=grid_r, column=0, sticky="w", pady=dp(4))

            dot = tk.Canvas(
                ch_cell,
                width=dot_sz,
                height=dot_sz,
                bg=THEME.bg_card,
                highlightthickness=0,
                bd=0,
            )
            dot_id = dot.create_oval(
                1, 1, dot_sz - 1, dot_sz - 1,
                fill=THEME.channel_colors[idx],
                outline="",
            )
            dot.pack(side=tk.LEFT, padx=(0, dp(6)))

            ch_lbl = tk.Label(
                ch_cell,
                text=f"CH{idx + 1} · {DEFAULT_CHANNEL_NAMES[idx]}",
                bg=THEME.bg_card,
                fg=THEME.text_primary,
                font=FONTS.ui_medium,
                anchor="w",
            )
            ch_lbl.pack(side=tk.LEFT)
            row_theme_refs.append((ch_cell, dot, dot_id, ch_lbl))

            chk = ttk.Checkbutton(
                card,
                text="",
                variable=en_var,
                style="Card.TCheckbutton",
            )
            chk.grid(row=grid_r, column=1, padx=(dp(8), 0), pady=dp(4))

            low_entry = ttk.Entry(
                card,
                textvariable=low_var,
                width=12,
                font=FONTS.ui,
            )
            low_entry.grid(row=grid_r, column=2, sticky="ew", padx=(dp(8), 0), pady=dp(4))

            high_entry = ttk.Entry(
                card,
                textvariable=high_var,
                width=12,
                font=FONTS.ui,
            )
            high_entry.grid(row=grid_r, column=3, sticky="ew", padx=(dp(8), 0), pady=dp(4))

        # 底部操作区：左侧快捷预设，右侧保存与取消
        action_bar = tk.Frame(outer, bg=THEME.bg_root)
        action_bar.pack(fill=tk.X, pady=(dp(12), 0))

        self._threshold_dialog_refs = {
            "outer": outer,
            "title": title_lbl,
            "subtitle": subtitle_lbl,
            "card": card,
            "header_labels": header_labels,
            "divider": divider,
            "rows": row_theme_refs,
            "action_bar": action_bar,
        }

        def _fill_recommended() -> None:
            for idx, (rec_low, rec_high) in enumerate(self.RECOMMENDED_THRESHOLDS):
                en_v, low_v, high_v = row_vars[idx]
                en_v.set(True)
                low_v.set(_fmt_bound(rec_low))
                high_v.set(_fmt_bound(rec_high))

        def _disable_all() -> None:
            for en_v, _low_v, _high_v in row_vars:
                en_v.set(False)

        def _close_dialog() -> None:
            self._threshold_dialog = None
            self._threshold_dialog_refs = None
            try:
                dlg.grab_release()
            except tk.TclError:
                pass
            try:
                dlg.destroy()
            except tk.TclError:
                pass

        def _save_and_apply() -> None:
            parsed: List[Dict[str, Any]] = []
            for idx, (en_v, low_v, high_v) in enumerate(row_vars):
                ch_label = f"CH{idx + 1} · {DEFAULT_CHANNEL_NAMES[idx]}"
                try:
                    low_val = _parse_threshold_input(low_v.get(), ch_label, "下限")
                    high_val = _parse_threshold_input(high_v.get(), ch_label, "上限")
                except ValueError as exc:
                    messagebox.showwarning("阈值输入无效", str(exc), parent=dlg)
                    return

                if low_val is not None and high_val is not None and low_val > high_val:
                    messagebox.showwarning(
                        "阈值范围无效",
                        f"通道「{ch_label}」的下限 ({low_val:g}) 不能大于上限 ({high_val:g})，请调整后再保存。",
                        parent=dlg,
                    )
                    return

                parsed.append(
                    {
                        "enabled": bool(en_v.get()),
                        "low": low_val,
                        "high": high_val,
                    }
                )

            _close_dialog()
            self.set_thresholds(parsed)
            if self._on_thresholds_changed is not None:
                self._on_thresholds_changed(self.get_thresholds())

        ttk.Button(
            action_bar,
            text="一键填推荐值",
            style="Tool.TButton",
            command=_fill_recommended,
        ).pack(side=tk.LEFT, padx=(0, dp(6)))

        ttk.Button(
            action_bar,
            text="全部关闭",
            style="Tool.TButton",
            command=_disable_all,
        ).pack(side=tk.LEFT)

        ttk.Button(
            action_bar,
            text="取消",
            style="TButton",
            command=_close_dialog,
        ).pack(side=tk.RIGHT)

        ttk.Button(
            action_bar,
            text="保存并应用",
            style="Primary.TButton",
            command=_save_and_apply,
        ).pack(side=tk.RIGHT, padx=(0, dp(8)))

        dlg.protocol("WM_DELETE_WINDOW", _close_dialog)
        dlg.bind("<Escape>", lambda _e: _close_dialog())
        dlg.bind("<Return>", lambda _e: _save_and_apply())

        # 按内容自适应尺寸并居中于父窗口，杜绝任意 DPI 裁切
        dlg.update_idletasks()
        apply_window_titlebar_theme(dlg, THEME.is_dark)
        req_w = max(dp(440), dlg.winfo_reqwidth())
        req_h = dlg.winfo_reqheight()
        try:
            px = parent_win.winfo_rootx() + (parent_win.winfo_width() - req_w) // 2
            py = parent_win.winfo_rooty() + (parent_win.winfo_height() - req_h) // 2
            scr_w = dlg.winfo_screenwidth()
            scr_h = dlg.winfo_screenheight()
            px = max(dp(12), min(px, max(dp(12), scr_w - req_w - dp(12))))
            py = max(dp(12), min(py, max(dp(12), scr_h - req_h - dp(40))))
            dlg.geometry(f"{req_w}x{req_h}+{px}+{py}")
        except tk.TclError:
            dlg.geometry(f"{req_w}x{req_h}")

        dlg.grab_set()
        dlg.focus_set()

    def _update_threshold_btn_label(self) -> None:
        enabled_cnt = sum(1 for item in self._thresholds if item.get("enabled"))
        text = f"阈值告警({enabled_cnt})" if enabled_cnt > 0 else "阈值告警"
        self._threshold_btn.configure(text=text)

    def _apply_kpi_tile_style(self, idx: int, *, is_alarm: bool) -> None:
        if is_alarm:
            bg = THEME.danger_bg
            border = THEME.danger
            title_fg = THEME.danger
            val_fg = THEME.danger
        else:
            bg = THEME.bg_input
            border = THEME.border_faint
            title_fg = THEME.text_muted
            val_fg = THEME.text_primary
        self._kpi_tiles[idx].configure(bg=bg, highlightbackground=border)
        self._kpi_inners[idx].configure(bg=bg)
        self._kpi_title_labels[idx].configure(bg=bg, fg=title_fg)
        self._kpi_labels[idx].configure(bg=bg, fg=val_fg)

    def _evaluate_and_render_sample(self, sample: SensorSample) -> None:
        alarms: List[str] = []
        for idx in range(4):
            val = sample.channels[idx]
            unit = DEFAULT_CHANNEL_UNITS[idx]
            base_txt = _fmt_telemetry(val, unit)
            rule = self._thresholds[idx]
            alarm_dir: Optional[str] = None
            if rule.get("enabled") and math.isfinite(val):
                low = rule.get("low")
                high = rule.get("high")
                if high is not None and val > high:
                    alarm_dir = "high"
                    alarms.append(
                        f"{DEFAULT_CHANNEL_NAMES[idx]} {val:.2f}{unit} > 上限 {high:g}{unit}"
                    )
                elif low is not None and val < low:
                    alarm_dir = "low"
                    alarms.append(
                        f"{DEFAULT_CHANNEL_NAMES[idx]} {val:.2f}{unit} < 下限 {low:g}{unit}"
                    )

            self._channel_alarm_states[idx] = alarm_dir
            if alarm_dir == "high":
                display_txt = f"{base_txt} ▲"
            elif alarm_dir == "low":
                display_txt = f"{base_txt} ▼"
            else:
                display_txt = base_txt

            self._kpi_labels[idx].configure(text=display_txt)
            self._apply_kpi_tile_style(idx, is_alarm=(alarm_dir is not None))

        if alarms != self._active_alarms:
            self._active_alarms = list(alarms)
            if self._on_threshold_alarm is not None:
                self._on_threshold_alarm(list(self._active_alarms))

    def update_ping_rtt(self, rtt_ms: Optional[float], ping_id: Optional[int] = None) -> None:
        """更新 PING 往返延迟显示。"""
        self._has_ping_rtt = True
        self._last_rtt_ms = rtt_ms
        self._last_ping_id = ping_id
        if rtt_ms is None:
            self._rtt_lbl.configure(text="RTT: 等待回复…", foreground=THEME.warning)
            return
        id_suffix = f" (0x{ping_id:08X})" if ping_id is not None else ""
        color = THEME.success_text if rtt_ms < 50.0 else (THEME.warning if rtt_ms < 200.0 else THEME.danger)
        self._rtt_lbl.configure(text=f"RTT: {rtt_ms:.2f} ms{id_suffix}", foreground=color)

    def refresh_theme(self) -> None:
        """深浅色主题热切换时原位刷新 MCU 闭环控制卡、四通道遥测卡与虚拟仿真卡的全部颜色。"""
        self._mcu_card.refresh_theme()
        self._telemetry_card.refresh_theme()
        self._sim_card.refresh_theme()
        self._mcu_divider.configure(bg=THEME.border_faint)

        for idx in range(4):
            self._kpi_bars[idx].configure(bg=THEME.channel_colors[idx])
            self._apply_kpi_tile_style(
                idx,
                is_alarm=(self._channel_alarm_states[idx] is not None),
            )

        if self._connected:
            if self._is_virtual:
                self._sim_hint_lbl.configure(foreground=THEME.purple_text)
            else:
                self._sim_hint_lbl.configure(foreground=THEME.text_muted)

            if self._last_led_state is not None:
                self.update_led_state(self._last_led_state)
            else:
                self._set_led_strip_style(THEME.bg_input, THEME.border)
                self._led_lamp.set_color(THEME.led_off, lit=False)
                self._led_state_lbl.configure(fg=THEME.text_muted)

            if self._has_ping_rtt:
                self.update_ping_rtt(self._last_rtt_ms, self._last_ping_id)
            else:
                self._rtt_lbl.configure(foreground=THEME.text_muted)
        else:
            self._sim_hint_lbl.configure(foreground=THEME.text_muted)
            self._set_led_strip_style(THEME.bg_input, THEME.border)
            self._led_lamp.set_color(THEME.led_off, lit=False)
            self._led_state_lbl.configure(fg=THEME.text_muted)
            self._rtt_lbl.configure(foreground=THEME.text_muted)

        self._refresh_threshold_dialog_theme()

    def _refresh_threshold_dialog_theme(self) -> None:
        """深浅色主题热切换时原位重绘已打开的阈值告警模态对话框全部控件与窗口标题栏。"""
        dlg = self._threshold_dialog
        if dlg is None:
            return
        try:
            if not dlg.winfo_exists():
                self._threshold_dialog = None
                self._threshold_dialog_refs = None
                return
            dlg.configure(bg=THEME.bg_root)
            refs = self._threshold_dialog_refs
            if refs:
                refs["outer"].configure(bg=THEME.bg_root)
                refs["title"].configure(bg=THEME.bg_root, fg=THEME.text_primary)
                refs["subtitle"].configure(bg=THEME.bg_root, fg=THEME.text_muted)
                refs["card"].configure(
                    bg=THEME.bg_card,
                    highlightbackground=THEME.border,
                    highlightcolor=THEME.border,
                )
                for lbl in refs["header_labels"]:
                    lbl.configure(bg=THEME.bg_card, fg=THEME.text_secondary)
                refs["divider"].configure(bg=THEME.border_faint)
                for idx, (ch_cell, dot, dot_id, ch_lbl) in enumerate(refs["rows"]):
                    ch_cell.configure(bg=THEME.bg_card)
                    dot.configure(bg=THEME.bg_card)
                    dot.itemconfigure(dot_id, fill=THEME.channel_colors[idx])
                    ch_lbl.configure(bg=THEME.bg_card, fg=THEME.text_primary)
                refs["action_bar"].configure(bg=THEME.bg_root)
            apply_window_titlebar_theme(dlg, THEME.is_dark)
        except tk.TclError:
            self._threshold_dialog = None
            self._threshold_dialog_refs = None

    def set_virtual_sim_state(
        self,
        *,
        output_mode: Optional[str] = None,
        sample_rate_hz: Optional[int] = None,
        baud_mismatch: Optional[bool] = None,
    ) -> None:
        """将底层 VirtualMCUTransport 当前参数同步回界面控件。"""
        if output_mode is not None and output_mode in self._sim_mode_key_to_label:
            self._sim_mode_var.set(self._sim_mode_key_to_label[output_mode])
        if sample_rate_hz is not None and str(sample_rate_hz) in self.RATE_CHOICES:
            self._rate_var.set(str(sample_rate_hz))
        if baud_mismatch is not None:
            self._baud_sim_var.set(bool(baud_mismatch))

    def reset_telemetry(self) -> None:
        """清空 4 通道数字读数并清除所有越限告警高亮。"""
        self._last_sample = None
        for idx in range(4):
            self._channel_alarm_states[idx] = None
            self._kpi_labels[idx].configure(text="--")
            self._apply_kpi_tile_style(idx, is_alarm=False)
        self._source_lbl.configure(text="数据来源: 等待传感器上报…")
        if self._active_alarms:
            self._active_alarms = []
            if self._on_threshold_alarm is not None:
                self._on_threshold_alarm([])

    # ------------------------------------------------------------------
    # 内部事件回调
    # ------------------------------------------------------------------
    def _emit_led(self, action: LedAction) -> None:
        period_ms = 500
        if action == LedAction.BLINK:
            raw = self._blink_ms_var.get().strip()
            try:
                period_ms = int(raw)
            except ValueError:
                messagebox.showwarning("闪烁周期无效", "请输入 50 ~ 2550 之间的整数毫秒值。", parent=self)
                return
            period_ms = max(50, min(2550, period_ms))
            self._blink_ms_var.set(str(period_ms))
        self._on_led_action(action, period_ms)

    def _handle_set_rate(self) -> None:
        try:
            rate = int(self._rate_var.get())
        except ValueError:
            return
        self._on_set_rate(rate)

    def _handle_sim_mode_selected(self, _event: tk.Event) -> None:
        mode_key = self._sim_mode_label_to_key.get(self._sim_mode_var.get(), "binary")
        self._on_sim_mode_change(mode_key)

    def _handle_baud_sim_toggle(self) -> None:
        self._on_sim_baud_mismatch_toggle(bool(self._baud_sim_var.get()))
