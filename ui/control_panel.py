"""左侧串口配置栏与通信/协议健康监测面板（Anthropic 暖象牙编辑风 + 全量高 DPI 缩放）。

负责呈现并收集所有底层串口参数（端口号、波特率、数据位、校验位、停止位、协议解析模式），
展示实时圆形状态指示灯与连接状态条，并实时刷新 TX/RX 字节统计、有效帧、CRC 错帧、
丢帧率(%) 与有界队列丢弃数等关键工程指标。
"""

from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from core.models import (
    PortInfo,
    ProtocolMode,
    STANDARD_BAUDRATES,
    SerialConfig,
    TrafficStats,
    VIRTUAL_MCU_PORT,
)
from core.settings import AppSettings
from ui.theme import (
    FONTS,
    SectionCard,
    StatusLed,
    THEME,
    dp,
)


def _format_stopbits(value: Any) -> str:
    """将停止位数值标准化为下拉框展示文本（'1' / '1.5' / '2'）。"""
    try:
        fval = float(value)
    except (TypeError, ValueError):
        return "1"
    if fval == 1.5:
        return "1.5"
    if fval == 2.0:
        return "2"
    return "1"


def _format_bytes(num_bytes: int) -> str:
    """将字节数格式化为易读字符串（同时保留小数值精确字节数）。"""
    if num_bytes < 10000:
        return f"{num_bytes:,} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024.0:.1f} KB"
    return f"{num_bytes / (1024.0 * 1024.0):.2f} MB"


class ControlPanel(ttk.Frame):
    """左侧串口连接配置 + 流量与协议健康卡片。"""

    # 协议模式下拉选项映射（展示文案 <-> 枚举值）
    PROTOCOL_OPTIONS: Tuple[Tuple[str, ProtocolMode], ...] = (
        ("AUTO 自动混流 (推荐)", ProtocolMode.AUTO),
        ("二进制帧 (AA 55 + CRC8)", ProtocolMode.BINARY),
        ("文本 CSV (ch1,ch2,...)", ProtocolMode.TEXT_CSV),
    )

    PARITY_OPTIONS: Tuple[str, ...] = ("N", "E", "O", "M", "S")
    BYTESIZE_OPTIONS: Tuple[str, ...] = ("8", "7", "6", "5")
    STOPBITS_OPTIONS: Tuple[str, ...] = ("1", "1.5", "2")
    ESP_RESET_MODE_OPTIONS: Tuple[Tuple[str, str], ...] = (
        ("自动识别 (推荐)", "auto"),
        ("经典串口桥 (CH340/CP2102)", "classic"),
        ("原生 USB-Serial/JTAG", "usb_jtag"),
    )

    def __init__(
        self,
        master: tk.Misc,
        *,
        on_refresh_ports: Callable[[], None],
        on_connect: Callable[[SerialConfig], None],
        on_disconnect: Callable[[], None],
        on_protocol_mode_change: Callable[[ProtocolMode], None],
        on_reset_stats: Callable[[], None],
        on_dtr_change: Optional[Callable[[bool], None]] = None,
        on_rts_change: Optional[Callable[[bool], None]] = None,
        on_auto_reconnect_change: Optional[Callable[[bool], None]] = None,
        on_cancel_reconnect: Optional[Callable[[], None]] = None,
        on_esp_reset: Optional[Callable[[str], None]] = None,
        on_esp_bootloader: Optional[Callable[[str], None]] = None,
        on_esp_reset_mode_change: Optional[Callable[[str], None]] = None,
    ) -> None:
        super().__init__(master, style="TFrame")

        self._on_refresh_ports = on_refresh_ports
        self._on_connect = on_connect
        self._on_disconnect = on_disconnect
        self._on_protocol_mode_change = on_protocol_mode_change
        self._on_reset_stats = on_reset_stats
        self._on_dtr_change = on_dtr_change
        self._on_rts_change = on_rts_change
        self._on_auto_reconnect_change = on_auto_reconnect_change
        self._on_cancel_reconnect = on_cancel_reconnect
        self._on_esp_reset = on_esp_reset
        self._on_esp_bootloader = on_esp_bootloader
        self._on_esp_reset_mode_change = on_esp_reset_mode_change

        self._connected: bool = False
        self._is_virtual_connected: bool = False
        self._esp_reset_busy: bool = False
        self._reconnecting: bool = False
        self._dtr_explicit: bool = False
        self._rts_explicit: bool = False
        self._reconnect_attempt: int = 0
        self._reconnect_max_attempts: int = 5
        self._reconnect_port: str = ""
        self._preferred_port: str = ""
        self._last_banner_text: str = ""
        self._last_error_state: bool = False
        self._last_stats: Optional[TrafficStats] = None
        self._label_to_device: Dict[str, str] = {}
        self._device_to_label: Dict[str, str] = {}
        self._proto_label_to_enum: Dict[str, ProtocolMode] = {
            label: mode for label, mode in self.PROTOCOL_OPTIONS
        }
        self._proto_enum_to_label: Dict[ProtocolMode, str] = {
            mode: label for label, mode in self.PROTOCOL_OPTIONS
        }
        self._esp_mode_label_to_key: Dict[str, str] = {
            label: key for label, key in self.ESP_RESET_MODE_OPTIONS
        }
        self._esp_mode_key_to_label: Dict[str, str] = {
            key: label for label, key in self.ESP_RESET_MODE_OPTIONS
        }

        self.grid_columnconfigure(0, weight=1)
        self._build_serial_card()
        self._build_health_card()

    # ------------------------------------------------------------------
    # 卡片 1：串口配置与连接开关
    # ------------------------------------------------------------------
    def _build_serial_card(self) -> None:
        card = SectionCard(
            self,
            "串口连接配置",
            accent_color=THEME.accent,
            eyebrow="SERIAL",
        )
        self._serial_card = card
        card.grid(row=0, column=0, sticky="ew", pady=(0, dp(10)))
        body = card.body
        body.grid_columnconfigure(1, weight=1)

        # 状态横幅条：圆形 LED + 连接状态文字
        self._status_strip = tk.Frame(
            body,
            bg=THEME.bg_input,
            highlightbackground=THEME.border,
            highlightthickness=1,
            padx=dp(10),
            pady=dp(7),
        )
        self._status_strip.grid(row=0, column=0, columnspan=3, sticky="ew", pady=(0, dp(9)))

        self._conn_led = StatusLed(
            self._status_strip,
            size=16,
            bg=THEME.bg_input,
            initial_color=THEME.led_off,
        )
        self._conn_led.pack(side=tk.LEFT, padx=(0, dp(8)))

        self._conn_banner = tk.Label(
            self._status_strip,
            text="未连接 · 请选择端口后打开",
            bg=THEME.bg_input,
            fg=THEME.text_muted,
            font=FONTS.ui_medium,
            anchor="w",
        )
        self._conn_banner.pack(side=tk.LEFT, fill=tk.X, expand=True)

        # 第 1 行：串口号 + 刷新按钮
        ttk.Label(body, text="串口号", style="Card.TLabel").grid(
            row=1, column=0, sticky="w", pady=dp(4), padx=(0, dp(8)),
        )
        self._port_var = tk.StringVar(value="")
        self._port_combo = ttk.Combobox(
            body,
            textvariable=self._port_var,
            state="readonly",
            font=FONTS.ui,
            width=16,
        )
        self._port_combo.grid(row=1, column=1, sticky="ew", pady=dp(4))

        self._refresh_btn = ttk.Button(
            body,
            text="刷新",
            style="Tool.TButton",
            command=self._on_refresh_ports,
        )
        self._refresh_btn.grid(row=1, column=2, padx=(dp(6), 0), pady=dp(4))

        # 第 2 行：波特率（支持预设与自定义输入）
        ttk.Label(body, text="波特率", style="Card.TLabel").grid(
            row=2, column=0, sticky="w", pady=dp(4), padx=(0, dp(8)),
        )
        self._baud_var = tk.StringVar(value="115200")
        self._baud_combo = ttk.Combobox(
            body,
            textvariable=self._baud_var,
            values=[str(b) for b in STANDARD_BAUDRATES],
            state="normal",  # 允许手动输入自定义波特率，连接前做严格整数校验
            font=FONTS.ui_medium,
        )
        self._baud_combo.grid(row=2, column=1, columnspan=2, sticky="ew", pady=dp(4))

        # 第 3 行：数据位 / 校验位 / 停止位（3 列均分布局）
        sub_row = ttk.Frame(body, style="Card.TFrame")
        sub_row.grid(row=3, column=0, columnspan=3, sticky="ew", pady=(dp(4), dp(4)))
        for col in range(3):
            sub_row.grid_columnconfigure(col, weight=1, uniform="uart_params")

        # 数据位
        f_data = ttk.Frame(sub_row, style="Card.TFrame")
        f_data.grid(row=0, column=0, sticky="ew", padx=(0, dp(5)))
        ttk.Label(f_data, text="数据位", style="CardMuted.TLabel").pack(anchor="w", pady=(0, dp(2)))
        self._bytesize_var = tk.StringVar(value="8")
        self._bytesize_combo = ttk.Combobox(
            f_data,
            textvariable=self._bytesize_var,
            values=list(self.BYTESIZE_OPTIONS),
            state="readonly",
            width=4,
            font=FONTS.ui,
        )
        self._bytesize_combo.pack(fill=tk.X)

        # 校验位
        f_par = ttk.Frame(sub_row, style="Card.TFrame")
        f_par.grid(row=0, column=1, sticky="ew", padx=dp(2))
        ttk.Label(f_par, text="校验位", style="CardMuted.TLabel").pack(anchor="w", pady=(0, dp(2)))
        self._parity_var = tk.StringVar(value="N")
        self._parity_combo = ttk.Combobox(
            f_par,
            textvariable=self._parity_var,
            values=list(self.PARITY_OPTIONS),
            state="readonly",
            width=4,
            font=FONTS.ui,
        )
        self._parity_combo.pack(fill=tk.X)

        # 停止位
        f_stop = ttk.Frame(sub_row, style="Card.TFrame")
        f_stop.grid(row=0, column=2, sticky="ew", padx=(dp(5), 0))
        ttk.Label(f_stop, text="停止位", style="CardMuted.TLabel").pack(anchor="w", pady=(0, dp(2)))
        self._stopbits_var = tk.StringVar(value="1")
        self._stopbits_combo = ttk.Combobox(
            f_stop,
            textvariable=self._stopbits_var,
            values=list(self.STOPBITS_OPTIONS),
            state="readonly",
            width=4,
            font=FONTS.ui,
        )
        self._stopbits_combo.pack(fill=tk.X)

        # 第 4 行：协议解析模式（支持在线热切换）
        ttk.Label(body, text="协议模式", style="Card.TLabel").grid(
            row=4, column=0, sticky="w", pady=dp(4), padx=(0, dp(8)),
        )
        self._proto_var = tk.StringVar(value=self.PROTOCOL_OPTIONS[0][0])
        self._proto_combo = ttk.Combobox(
            body,
            textvariable=self._proto_var,
            values=[label for label, _ in self.PROTOCOL_OPTIONS],
            state="readonly",
            font=FONTS.small,
        )
        self._proto_combo.grid(row=4, column=1, columnspan=2, sticky="ew", pady=dp(4))
        self._proto_combo.bind("<<ComboboxSelected>>", self._on_proto_selected)

        # 第 5 行：硬件流控 / 引脚电平与断线自动重连（紧凑 2 行控制条）
        hw_strip = ttk.Frame(body, style="Card.TFrame")
        hw_strip.grid(row=5, column=0, columnspan=3, sticky="ew", pady=(dp(4), dp(2)))
        hw_strip.grid_columnconfigure(0, weight=1)

        hw_row_a = ttk.Frame(hw_strip, style="Card.TFrame")
        hw_row_a.grid(row=0, column=0, sticky="ew", pady=(0, dp(2)))

        self._rtscts_var = tk.BooleanVar(value=False)
        self._rtscts_chk = ttk.Checkbutton(
            hw_row_a,
            text="RTS/CTS 流控",
            variable=self._rtscts_var,
            style="Card.TCheckbutton",
            command=self._handle_rtscts_toggle,
        )
        self._rtscts_chk.pack(side=tk.LEFT, padx=(0, dp(10)))

        self._dtr_var = tk.BooleanVar(value=False)
        self._dtr_chk = ttk.Checkbutton(
            hw_row_a,
            text="DTR",
            variable=self._dtr_var,
            style="Card.TCheckbutton",
            command=self._handle_dtr_toggle,
        )
        self._dtr_chk.pack(side=tk.LEFT, padx=(0, dp(10)))

        self._rts_var = tk.BooleanVar(value=False)
        self._rts_chk = ttk.Checkbutton(
            hw_row_a,
            text="RTS",
            variable=self._rts_var,
            style="Card.TCheckbutton",
            command=self._handle_rts_toggle,
        )
        self._rts_chk.pack(side=tk.LEFT)

        hw_row_b = ttk.Frame(hw_strip, style="Card.TFrame")
        hw_row_b.grid(row=1, column=0, sticky="ew")

        self._auto_reconnect_var = tk.BooleanVar(value=True)
        self._auto_reconnect_chk = ttk.Checkbutton(
            hw_row_b,
            text="断线自动重连",
            variable=self._auto_reconnect_var,
            style="Card.TCheckbutton",
            command=self._handle_auto_reconnect_toggle,
        )
        self._auto_reconnect_chk.pack(side=tk.LEFT)

        # 第 6 行：打开/关闭串口（或取消重连）主开关按钮
        self._toggle_btn = ttk.Button(
            body,
            text="打开串口",
            style="Success.TButton",
            command=self._handle_toggle_connect,
        )
        self._toggle_btn.grid(row=6, column=0, columnspan=3, sticky="ew", pady=(dp(6), 0))

        # 第 7~8 行：ESP32 全系列 / ESP8266 硬件复位、一键进下载模式与时序策略选择
        self._esp_divider = tk.Frame(body, bg=THEME.border_faint, height=1)
        self._esp_divider.grid(row=7, column=0, columnspan=3, sticky="ew", pady=(dp(8), dp(6)))

        esp_box = ttk.Frame(body, style="Card.TFrame")
        esp_box.grid(row=8, column=0, columnspan=3, sticky="ew")
        esp_box.grid_columnconfigure(0, weight=1)

        esp_btn_row = ttk.Frame(esp_box, style="Card.TFrame")
        esp_btn_row.grid(row=0, column=0, sticky="ew", pady=(0, dp(5)))
        esp_btn_row.grid_columnconfigure(0, weight=1, uniform="esp_btn")
        esp_btn_row.grid_columnconfigure(1, weight=1, uniform="esp_btn")

        self._esp_reset_btn = ttk.Button(
            esp_btn_row,
            text="ESP 复位运行",
            style="Tool.TButton",
            command=self._handle_esp_reset_click,
        )
        self._esp_reset_btn.grid(row=0, column=0, sticky="ew", padx=(0, dp(4)))

        self._esp_boot_btn = ttk.Button(
            esp_btn_row,
            text="进下载模式",
            style="Tool.TButton",
            command=self._handle_esp_boot_click,
        )
        self._esp_boot_btn.grid(row=0, column=1, sticky="ew", padx=(dp(4), 0))

        esp_mode_row = ttk.Frame(esp_box, style="Card.TFrame")
        esp_mode_row.grid(row=1, column=0, sticky="ew")
        esp_mode_row.grid_columnconfigure(1, weight=1)

        ttk.Label(esp_mode_row, text="ESP 复位时序", style="CardMuted.TLabel").grid(
            row=0, column=0, sticky="w", padx=(0, dp(8)),
        )
        self._esp_reset_mode_var = tk.StringVar(value=self.ESP_RESET_MODE_OPTIONS[0][0])
        self._esp_reset_mode_combo = ttk.Combobox(
            esp_mode_row,
            textvariable=self._esp_reset_mode_var,
            values=[lbl for lbl, _ in self.ESP_RESET_MODE_OPTIONS],
            state="readonly",
            font=FONTS.small,
        )
        self._esp_reset_mode_combo.grid(row=0, column=1, sticky="ew")
        self._esp_reset_mode_combo.bind(
            "<<ComboboxSelected>>", self._on_esp_reset_mode_selected
        )

        self._sync_hw_pin_states()

    # ------------------------------------------------------------------
    # 卡片 2：流量与协议健康实时统计
    # ------------------------------------------------------------------
    def _build_health_card(self) -> None:
        card = SectionCard(
            self,
            "流量与协议健康",
            accent_color=THEME.success,
            eyebrow="HEALTH",
        )
        self._health_card = card
        card.grid(row=1, column=0, sticky="ew", pady=(0, dp(10)))
        body = card.body
        body.grid_columnconfigure(0, weight=1, uniform="health_col")
        body.grid_columnconfigure(1, weight=1, uniform="health_col")

        self._health_tiles: List[tk.Frame] = []
        self._health_title_labels: List[tk.Label] = []
        self._metric_labels: Dict[str, tk.Label] = {}
        tx_fg = THEME.accent if THEME.is_dark else THEME.accent_pressed
        metrics = [
            ("tx_bytes", "发送字节 (TX)", "0 B", tx_fg),
            ("rx_bytes", "接收字节 (RX)", "0 B", THEME.success_text),
            ("valid_frames", "有效协议帧", "0", THEME.text_primary),
            ("crc_errors", "CRC 错帧", "0", THEME.text_primary),
            ("drop_rate", "丢帧率 (%)", "0.00%", THEME.text_primary),
            ("queue_drops", "队列丢弃", "0", THEME.text_primary),
        ]

        for idx, (key, title, initial, fg_color) in enumerate(metrics):
            r = idx // 2
            c = idx % 2
            tile = tk.Frame(
                body,
                bg=THEME.bg_input,
                highlightbackground=THEME.border_faint,
                highlightthickness=1,
                padx=dp(9),
                pady=dp(6),
            )
            tile.grid(
                row=r,
                column=c,
                sticky="ew",
                padx=(0 if c == 0 else dp(4), dp(4) if c == 0 else 0),
                pady=dp(3),
            )
            self._health_tiles.append(tile)

            t_lbl = tk.Label(
                tile,
                text=title,
                bg=THEME.bg_input,
                fg=THEME.text_muted,
                font=FONTS.small,
                anchor="w",
            )
            t_lbl.pack(fill=tk.X)
            self._health_title_labels.append(t_lbl)

            val_lbl = tk.Label(
                tile,
                text=initial,
                bg=THEME.bg_input,
                fg=fg_color,
                font=FONTS.kpi_sm,
                anchor="w",
            )
            val_lbl.pack(fill=tk.X, pady=(dp(2), 0))
            self._metric_labels[key] = val_lbl

        # 底部细项摘要 + 重置计数按钮
        foot = ttk.Frame(body, style="Card.TFrame")
        foot.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(dp(7), 0))

        self._extra_stats_lbl = ttk.Label(
            foot,
            text="传感帧: 0 · 同步/尾错: 0",
            style="CardMuted.TLabel",
            font=FONTS.small,
        )
        self._extra_stats_lbl.pack(side=tk.LEFT)

        ttk.Button(
            foot,
            text="重置计数",
            style="Tool.TButton",
            command=self._on_reset_stats,
        ).pack(side=tk.RIGHT)

    # ------------------------------------------------------------------
    # 公开接口（供 MainWindow 调用）
    # ------------------------------------------------------------------
    def set_ports(self, ports: Sequence[PortInfo], preserve_selection: bool = True) -> None:
        """刷新可用串口下拉列表，优先默认选中 VIRTUAL-MCU 或保留当前选中项。"""
        prev_device = self.get_selected_port() if preserve_selection else ""

        self._label_to_device.clear()
        self._device_to_label.clear()
        labels = []
        for info in ports:
            lbl = info.display_label
            if lbl in self._label_to_device:
                lbl = f"{lbl} ({info.device})"
            self._label_to_device[lbl] = info.device
            self._device_to_label[info.device] = lbl
            labels.append(lbl)

        self._port_combo.configure(values=labels)

        if not labels:
            self._port_var.set("")
            return

        if prev_device and prev_device in self._device_to_label:
            self._port_var.set(self._device_to_label[prev_device])
        elif self._preferred_port and self._preferred_port in self._device_to_label:
            self._port_var.set(self._device_to_label[self._preferred_port])
        elif VIRTUAL_MCU_PORT in self._device_to_label:
            self._port_var.set(self._device_to_label[VIRTUAL_MCU_PORT])
        else:
            self._port_var.set(labels[0])

    def select_port(self, device_name: str) -> bool:
        """按端口设备名（如 'VIRTUAL-MCU' 或 'COM3'）选中下拉框中的项。"""
        lbl = self._device_to_label.get(device_name)
        if lbl is None:
            return False
        self._port_var.set(lbl)
        return True

    def get_selected_port(self) -> str:
        """获取当前选中的串口设备名（如 'COM3' 或 'VIRTUAL-MCU'）。"""
        label = self._port_var.get().strip()
        return self._label_to_device.get(label, label)

    def get_protocol_mode(self) -> ProtocolMode:
        """获取当前选中的协议解析模式枚举。"""
        return self._proto_label_to_enum.get(self._proto_var.get(), ProtocolMode.AUTO)

    def build_serial_config(self) -> SerialConfig:
        """读取并严格校验当前表单参数，构建 SerialConfig。"""
        port = self.get_selected_port()
        if not port:
            raise ValueError("未选择任何串口，请先点击「刷新」扫描可用端口。")

        baud_raw = self._baud_var.get().strip()
        try:
            baudrate = int(baud_raw)
        except ValueError as exc:
            raise ValueError(f"波特率 '{baud_raw}' 不是有效整数，请输入如 9600 / 115200 / 921600。") from exc
        if not (300 <= baudrate <= 12_000_000):
            raise ValueError(f"波特率 {baudrate} 超出合理范围（300 ~ 12,000,000 bps）。")

        bytesize = int(self._bytesize_var.get())
        parity = self._parity_var.get().strip().upper()
        stopbits = float(self._stopbits_var.get())
        mode = self.get_protocol_mode()
        rtscts = bool(self._rtscts_var.get())
        dtr_checked = bool(self._dtr_var.get())
        rts_checked = bool(self._rts_var.get())
        dtr_val: Optional[bool] = dtr_checked if (self._dtr_explicit or dtr_checked) else None
        rts_val: Optional[bool] = (
            rts_checked if ((self._rts_explicit or rts_checked) and not rtscts) else None
        )

        return SerialConfig(
            port=port,
            baudrate=baudrate,
            bytesize=bytesize,
            parity=parity,
            stopbits=stopbits,
            timeout=0.02,
            protocol_mode=mode,
            rtscts=rtscts,
            dtr=dtr_val,
            rts=rts_val,
        )

    def get_auto_reconnect(self) -> bool:
        """返回当前是否启用物理串口断线自动重连。"""
        return bool(self._auto_reconnect_var.get())

    def set_auto_reconnect(self, enabled: bool) -> None:
        """设置断线自动重连开关状态（不主动触发外部回调）。"""
        self._auto_reconnect_var.set(bool(enabled))

    def set_reconnecting(
        self,
        reconnecting: bool,
        attempt: int = 0,
        max_attempts: int = 5,
        port: str = "",
    ) -> None:
        """切换热拔插自动重连视觉状态（暖陶土告警灯 + 取消重连按钮）或恢复常规连接态。"""
        self._reconnecting = bool(reconnecting)
        if self._reconnecting:
            self._reconnect_attempt = max(0, int(attempt))
            self._reconnect_max_attempts = max(1, int(max_attempts))
            self._reconnect_port = str(port).strip()

            self._set_uart_inputs_locked(True)
            strip_bg = THEME.warning_bg
            strip_bd = THEME.warning_border
            self._status_strip.configure(bg=strip_bg, highlightbackground=strip_bd)
            self._conn_led.configure(bg=strip_bg)
            self._conn_led.set_color(THEME.warning, lit=True)

            port_part = f" {self._reconnect_port}" if self._reconnect_port else ""
            banner_txt = (
                f"重连中{port_part} "
                f"({self._reconnect_attempt}/{self._reconnect_max_attempts})…"
            )
            self._conn_banner.configure(
                bg=strip_bg,
                text=banner_txt,
                fg=THEME.warning,
            )
            self._toggle_btn.configure(text="取消重连", style="Warning.TButton")
            return

        self._reconnect_attempt = 0
        self._reconnect_port = ""
        self.set_connected(
            self._connected,
            banner_text=self._last_banner_text,
            error_state=self._last_error_state,
            is_virtual=self._is_virtual_connected,
        )

    def apply_settings(self, settings: AppSettings) -> None:
        """将持久化会话配置安全还原到串口配置表单中。"""
        cfg = AppSettings.from_dict(settings) if isinstance(settings, dict) else settings

        try:
            baud = int(cfg.baudrate)
            if 300 <= baud <= 12_000_000:
                self._baud_var.set(str(baud))
        except (TypeError, ValueError):
            pass

        bs_str = str(cfg.bytesize)
        if bs_str in self.BYTESIZE_OPTIONS:
            self._bytesize_var.set(bs_str)

        par_str = str(cfg.parity).strip().upper()
        if par_str in self.PARITY_OPTIONS:
            self._parity_var.set(par_str)

        self._stopbits_var.set(_format_stopbits(cfg.stopbits))
        self._rtscts_var.set(bool(cfg.rtscts))
        saved_dtr = getattr(cfg, "dtr", None)
        if saved_dtr is None:
            self._dtr_explicit = False
            self._dtr_var.set(False)
        else:
            self._dtr_explicit = True
            self._dtr_var.set(bool(saved_dtr))
        saved_rts = getattr(cfg, "rts", None)
        if saved_rts is None:
            self._rts_explicit = False
            self._rts_var.set(False)
        else:
            self._rts_explicit = True
            self._rts_var.set(bool(saved_rts))
        self._auto_reconnect_var.set(bool(cfg.auto_reconnect))

        raw_mode = cfg.protocol_mode
        mode_enum = ProtocolMode.AUTO
        if isinstance(raw_mode, ProtocolMode):
            mode_enum = raw_mode
        else:
            mode_val = str(raw_mode).strip().lower()
            for candidate in ProtocolMode:
                if candidate.value == mode_val:
                    mode_enum = candidate
                    break
        mode_label = self._proto_enum_to_label.get(mode_enum)
        if mode_label is not None:
            self._proto_var.set(mode_label)

        saved_port = str(getattr(cfg, "port", "") or "").strip()
        self._preferred_port = saved_port
        if saved_port and saved_port in self._device_to_label:
            self.select_port(saved_port)
        elif self._device_to_label and VIRTUAL_MCU_PORT in self._device_to_label:
            self.select_port(VIRTUAL_MCU_PORT)

        self.set_esp_reset_mode(str(getattr(cfg, "esp_reset_mode", "auto") or "auto"))
        self._sync_hw_pin_states()

    def export_settings_fields(self) -> Dict[str, Any]:
        """导出串口配置卡片全部可持久化字段，供 MainWindow 写入 AppSettings。"""
        port = self.get_selected_port() or self._preferred_port or VIRTUAL_MCU_PORT
        try:
            baudrate = int(self._baud_var.get().strip())
            if not (300 <= baudrate <= 12_000_000):
                baudrate = 115200
        except ValueError:
            baudrate = 115200

        try:
            bytesize = int(self._bytesize_var.get())
            if str(bytesize) not in self.BYTESIZE_OPTIONS:
                bytesize = 8
        except ValueError:
            bytesize = 8

        parity = self._parity_var.get().strip().upper()
        if parity not in self.PARITY_OPTIONS:
            parity = "N"

        try:
            stopbits = float(self._stopbits_var.get())
            if stopbits not in (1.0, 1.5, 2.0):
                stopbits = 1.0
        except ValueError:
            stopbits = 1.0

        dtr_checked = bool(self._dtr_var.get())
        rts_checked = bool(self._rts_var.get())
        return {
            "port": port,
            "baudrate": baudrate,
            "bytesize": bytesize,
            "parity": parity,
            "stopbits": stopbits,
            "rtscts": bool(self._rtscts_var.get()),
            "dtr": dtr_checked if (self._dtr_explicit or dtr_checked) else None,
            "rts": rts_checked if (self._rts_explicit or rts_checked) else None,
            "auto_reconnect": bool(self._auto_reconnect_var.get()),
            "protocol_mode": self.get_protocol_mode().value,
            "esp_reset_mode": self.get_esp_reset_mode(),
        }

    def get_esp_reset_mode(self) -> str:
        """返回当前选择的 ESP 复位时序策略 ('auto' | 'classic' | 'usb_jtag')。"""
        return self._esp_mode_label_to_key.get(
            self._esp_reset_mode_var.get(), "auto"
        )

    def set_esp_reset_mode(self, mode: str) -> None:
        """设置 ESP 复位时序策略下拉框显示值。"""
        key = str(mode).strip().lower()
        label = self._esp_mode_key_to_label.get(
            key, self.ESP_RESET_MODE_OPTIONS[0][0]
        )
        if self._esp_reset_mode_var.get() != label:
            self._esp_reset_mode_var.set(label)

    def set_esp_reset_busy(self, busy: bool) -> None:
        """设置 ESP 硬件复位/进下载模式按钮执行中状态。"""
        self._esp_reset_busy = bool(busy)
        self._sync_hw_pin_states()

    def sync_modem_lines(self, *, dtr: bool, rts: bool) -> None:
        """静默同步界面 DTR/RTS 复选框显示电平，不改变“默认不触碰引脚 (None)”语义。"""
        self._dtr_var.set(bool(dtr))
        self._rts_var.set(bool(rts))

    def _set_uart_inputs_locked(self, locked: bool) -> None:
        cfg_state = "disabled" if locked else "readonly"
        baud_state = "disabled" if locked else "normal"
        self._port_combo.configure(state=cfg_state)
        self._baud_combo.configure(state=baud_state)
        self._bytesize_combo.configure(state=cfg_state)
        self._parity_combo.configure(state=cfg_state)
        self._stopbits_combo.configure(state=cfg_state)
        self._refresh_btn.configure(state="disabled" if locked else "normal")
        self._sync_hw_pin_states()

    def _sync_hw_pin_states(self) -> None:
        locked = self._connected or self._reconnecting
        self._rtscts_chk.configure(state="disabled" if locked else "normal")
        self._dtr_chk.configure(state="normal")
        rts_allowed = not bool(self._rtscts_var.get())
        self._rts_chk.configure(state="normal" if rts_allowed else "disabled")
        esp_ready = (
            self._connected
            and not self._reconnecting
            and not self._is_virtual_connected
            and rts_allowed
            and not self._esp_reset_busy
        )
        esp_state = "normal" if esp_ready else "disabled"
        self._esp_reset_btn.configure(state=esp_state)
        self._esp_boot_btn.configure(state=esp_state)

    def set_connected(
        self,
        connected: bool,
        banner_text: str = "",
        error_state: bool = False,
        *,
        is_virtual: bool = False,
    ) -> None:
        """切换连接/断开视觉状态，并锁定或解锁串口底层配置项。"""
        self._connected = bool(connected)
        self._is_virtual_connected = bool(is_virtual) if self._connected else False
        if not self._connected:
            self._esp_reset_busy = False
        self._reconnecting = False
        self._last_banner_text = banner_text
        self._last_error_state = bool(error_state)
        self._set_uart_inputs_locked(self._connected)

        if self._connected:
            strip_bg = THEME.success_surface
            strip_bd = THEME.success
            self._status_strip.configure(bg=strip_bg, highlightbackground=strip_bd)
            self._conn_led.configure(bg=strip_bg)
            self._conn_led.set_color(THEME.success, lit=True)
            self._conn_banner.configure(
                bg=strip_bg,
                text=banner_text or f"已连接 {self.get_selected_port()}",
                fg=THEME.success_text,
            )
            self._toggle_btn.configure(text="关闭串口", style="Danger.TButton")
        elif error_state:
            strip_bg = THEME.danger_surface
            strip_bd = THEME.danger_border
            self._status_strip.configure(bg=strip_bg, highlightbackground=strip_bd)
            self._conn_led.configure(bg=strip_bg)
            self._conn_led.set_color(THEME.danger, lit=True)
            self._conn_banner.configure(
                bg=strip_bg,
                text=banner_text or "连接异常 / 设备已断开",
                fg=THEME.danger,
            )
            self._toggle_btn.configure(text="打开串口", style="Success.TButton")
        else:
            strip_bg = THEME.bg_input
            strip_bd = THEME.border
            self._status_strip.configure(bg=strip_bg, highlightbackground=strip_bd)
            self._conn_led.configure(bg=strip_bg)
            self._conn_led.set_color(THEME.led_off, lit=False)
            self._conn_banner.configure(
                bg=strip_bg,
                text=banner_text or "未连接 · 请选择端口后打开",
                fg=THEME.text_muted,
            )
            self._toggle_btn.configure(text="打开串口", style="Success.TButton")

    def update_stats(self, stats: TrafficStats) -> None:
        """用最新流量与协议统计快照刷新面板数字与异常高亮色。"""
        self._last_stats = stats
        p = stats.protocol
        tx_fg = THEME.accent if THEME.is_dark else THEME.accent_pressed
        self._metric_labels["tx_bytes"].configure(text=_format_bytes(stats.tx_bytes), fg=tx_fg)
        self._metric_labels["rx_bytes"].configure(text=_format_bytes(stats.rx_bytes), fg=THEME.success_text)
        self._metric_labels["valid_frames"].configure(text=f"{p.valid_frames:,}", fg=THEME.text_primary)

        crc_fg = THEME.danger if p.crc_errors > 0 else THEME.text_primary
        self._metric_labels["crc_errors"].configure(text=f"{p.crc_errors:,}", fg=crc_fg)

        drop_pct = p.drop_rate_percent
        if drop_pct >= 5.0:
            drop_fg = THEME.danger
        elif drop_pct > 0.0:
            drop_fg = THEME.warning
        else:
            drop_fg = THEME.success_text if p.expected_sensor_frames > 0 else THEME.text_primary
        self._metric_labels["drop_rate"].configure(
            text=f"{drop_pct:.2f}% ({p.dropped_frames})",
            fg=drop_fg,
        )

        q_fg = THEME.warning if stats.queue_dropped_events > 0 else THEME.text_primary
        self._metric_labels["queue_drops"].configure(text=f"{stats.queue_dropped_events:,}", fg=q_fg)

        self._extra_stats_lbl.configure(
            text=f"传感帧: {p.received_sensor_frames:,} · 同步/尾错: {p.sync_errors + p.tail_errors:,}",
        )

    def refresh_theme(self) -> None:
        """深浅色主题热切换时原位刷新串口配置卡与协议健康统计卡的全部颜色。"""
        self._serial_card.refresh_theme()
        self._health_card.refresh_theme()
        self._esp_divider.configure(bg=THEME.border_faint)
        if self._reconnecting:
            self.set_reconnecting(
                True,
                attempt=self._reconnect_attempt,
                max_attempts=self._reconnect_max_attempts,
                port=self._reconnect_port,
            )
        else:
            self.set_connected(
                self._connected,
                banner_text=self._last_banner_text,
                error_state=self._last_error_state,
                is_virtual=self._is_virtual_connected,
            )
        for tile in self._health_tiles:
            tile.configure(bg=THEME.bg_input, highlightbackground=THEME.border_faint)
        for t_lbl in self._health_title_labels:
            t_lbl.configure(bg=THEME.bg_input, fg=THEME.text_muted)

        tx_fg = THEME.accent if THEME.is_dark else THEME.accent_pressed
        default_fgs = {
            "tx_bytes": tx_fg,
            "rx_bytes": THEME.success_text,
            "valid_frames": THEME.text_primary,
            "crc_errors": THEME.text_primary,
            "drop_rate": THEME.text_primary,
            "queue_drops": THEME.text_primary,
        }
        for key, lbl in self._metric_labels.items():
            lbl.configure(bg=THEME.bg_input, fg=default_fgs.get(key, THEME.text_primary))

        if self._last_stats is not None:
            self.update_stats(self._last_stats)

    # ------------------------------------------------------------------
    # 内部事件回调
    # ------------------------------------------------------------------
    def _handle_toggle_connect(self) -> None:
        if self._reconnecting:
            if self._on_cancel_reconnect is not None:
                self._on_cancel_reconnect()
            else:
                self.set_reconnecting(False)
            return
        if self._connected:
            self._on_disconnect()
        else:
            try:
                cfg = self.build_serial_config()
            except ValueError as exc:
                self.set_connected(False, banner_text="参数校验失败", error_state=True)
                messagebox.showwarning("串口参数无效", str(exc), parent=self)
                return
            self._on_connect(cfg)

    def _on_proto_selected(self, _event: tk.Event) -> None:
        self._on_protocol_mode_change(self.get_protocol_mode())

    def _handle_rtscts_toggle(self) -> None:
        self._sync_hw_pin_states()

    def _handle_dtr_toggle(self) -> None:
        self._dtr_explicit = True
        if self._on_dtr_change is not None:
            self._on_dtr_change(bool(self._dtr_var.get()))

    _on_dtr_toggle = _handle_dtr_toggle

    def _handle_rts_toggle(self) -> None:
        self._rts_explicit = True
        if bool(self._rtscts_var.get()):
            return
        if self._on_rts_change is not None:
            self._on_rts_change(bool(self._rts_var.get()))

    _on_rts_toggle = _handle_rts_toggle

    def _handle_auto_reconnect_toggle(self) -> None:
        if self._on_auto_reconnect_change is not None:
            self._on_auto_reconnect_change(bool(self._auto_reconnect_var.get()))

    def _handle_esp_reset_click(self) -> None:
        if self._on_esp_reset is not None:
            self._on_esp_reset(self.get_esp_reset_mode())

    def _handle_esp_boot_click(self) -> None:
        if self._on_esp_bootloader is not None:
            self._on_esp_bootloader(self.get_esp_reset_mode())

    def _on_esp_reset_mode_selected(self, _event: tk.Event) -> None:
        if self._on_esp_reset_mode_change is not None:
            self._on_esp_reset_mode_change(self.get_esp_reset_mode())
