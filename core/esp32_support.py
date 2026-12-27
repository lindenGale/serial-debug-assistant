"""
L1-PC-024《串口调试助手上位机》Espressif ESP32 全系列与 ESP8266/ESP-12F 调试支持核心模块。

设计原则：
1. 本模块仅依赖 Python 标准库，严格保持 `core/` 层零反向依赖。
2. 覆盖全系列 ESP32（ESP32 / WROOM / WROVER / PICO / MINI、ESP32-S2、ESP32-S3、
   ESP32-C2、ESP32-C3、ESP32-C5、ESP32-C6、ESP32-C61、ESP32-H2、ESP32-P4）及
   ESP8266 / ESP-12F：
   - USB VID/PID 与常见 USB-UART 桥接芯片识别（含乐鑫原生 VID 0x303A 与 CP210x/CH340/CH9102/FTDI）；
   - 双策略 DTR/RTS 硬件复位与进 ROM 下载模式时序（Classic 双三极管电路 + 原生 USB-Serial/JTAG）；
   - ESP-IDF ANSI SGR 彩色日志解析与剔除工具（支持跨分包不完整 ESC 序列拼接）；
   - 运行时启动/芯片识别/下载模式/Guru Meditation Panic/Brownout 欠压/看门狗诊断识别；
   - 标准 ESP-AT 调试快捷指令集定义。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import re
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

ESPRESSIF_VID: int = 0x303A

# 常见硬件识别正则表达式
_VID_PID_COLON_RE = re.compile(r"VID:PID=([0-9A-Fa-f]{4}):([0-9A-Fa-f]{4})", re.IGNORECASE)
_VID_PID_WIN_RE = re.compile(r"VID_([0-9A-Fa-f]{4}).*?PID_([0-9A-Fa-f]{4})", re.IGNORECASE)
_TRAILING_COM_RE = re.compile(r"\s*\(COM\d+\)\s*$", re.IGNORECASE)

# 有界、非回溯 ECMA-48 CSI / SGR / OSC 正则表达式
ANSI_CSI_BYTES_RE = re.compile(rb"\x1b\[[0-9:;<=>?]{0,32}[ -/]{0,4}[@-~]")
ANSI_SGR_BYTES_RE = re.compile(rb"\x1b\[[0-9:;]{0,32}m")
ANSI_OSC_BYTES_RE = re.compile(rb"\x1b\][^\x07\x1b]{0,128}(?:\x07|\x1b\\)")
ANSI_TRAILING_INCOMPLETE_BYTES_RE = re.compile(
    rb"\x1b(?:\[[0-9:;<=>?]{0,32}[ -/]{0,4}|\][^\x07\x1b]{0,128}\x1b?)?$"
)
ANSI_CSI_STR_RE = re.compile(r"\x1b\[[0-9:;<=>?]{0,32}[ -/]{0,4}[@-~]")
ANSI_OSC_STR_RE = re.compile(r"\x1b\][^\x07\x1b]{0,128}(?:\x07|\x1b\\)")

_ANSI_TOKEN_STR_RE = re.compile(r"\x1b\[([0-9:;<=>?]{0,32})([ -/]{0,4})([@-~])")
_LONE_ESC_NOT_SGR_BYTES_RE = re.compile(rb"\x1b(?!\[[0-9:;]{0,32}m)")

# 通用操作系统占位描述（忽略大小写及末尾 (COMx) 后比对）
_GENERIC_DESC_SET = frozenset(
    {
        "",
        "usb 串行设备",
        "usb serial device",
        "communications port",
        "通讯端口",
        "通信端口",
        "usb serial port",
        "usb 串行端口",
    }
)

# 桥接芯片与原厂芯片 VID/PID 映射表
_BRIDGE_CHIP_TABLE: Dict[Tuple[int, int], str] = {
    # Silicon Labs CP210x
    (0x10C4, 0xEA60): "CP210x USB-UART (ESP32/ESP8266 常用)",
    (0x10C4, 0xEA70): "CP210x USB-UART (ESP32/ESP8266 常用)",
    (0x10C4, 0xEA71): "CP210x USB-UART (ESP32/ESP8266 常用)",
    # WCH CH340 / CH341
    (0x1A86, 0x7523): "CH340/CH341 USB-UART (ESP32/ESP-12F 常用)",
    (0x1A86, 0x7522): "CH340/CH341 USB-UART (ESP32/ESP-12F 常用)",
    (0x1A86, 0x7584): "CH340/CH341 USB-UART (ESP32/ESP-12F 常用)",
    (0x1A86, 0x5523): "CH340/CH341 USB-UART (ESP32/ESP-12F 常用)",
    # WCH CH9102 / CH343 / CH342
    (0x1A86, 0x55D4): "WCH 高速 USB-UART (CH9102/CH343)",
    (0x1A86, 0x55D3): "WCH 高速 USB-UART (CH9102/CH343)",
    (0x1A86, 0x55D2): "WCH 高速 USB-UART (CH9102/CH343)",
    (0x1A86, 0x55D5): "WCH 高速 USB-UART (CH9102/CH343)",
    (0x1A86, 0x55D8): "WCH 高速 USB-UART (CH9102/CH343)",
    # FTDI
    (0x0403, 0x6001): "FTDI USB-UART",
    (0x0403, 0x6010): "FTDI USB-UART",
    (0x0403, 0x6011): "FTDI USB-UART",
    (0x0403, 0x6014): "FTDI USB-UART",
    (0x0403, 0x6015): "FTDI USB-UART",
    # Prolific PL2303
    (0x067B, 0x2303): "PL2303 USB-UART",
    (0x067B, 0x23A3): "PL2303 USB-UART",
    (0x067B, 0x23C3): "PL2303 USB-UART",
}

_TINYUSB_PIDS = frozenset({0x4001, 0x4002, 0x4003, 0x4004, 0x4005, 0x4006})

# ESP 运行时日志诊断正则
_ESP_ROM_RE = re.compile(r"ESP-ROM:\s*(esp32[a-z0-9]*)", re.IGNORECASE)
_ESP32_ETS_RE = re.compile(r"ets\s+(?:Jun\s+8\s+2016|Jul\s+29\s+2019)", re.IGNORECASE)
_ESP8266_ETS_RE = re.compile(r"ets\s+Jan\s+8\s+2013", re.IGNORECASE)
_DOWNLOAD_BOOT_RE = re.compile(
    r"waiting for download|boot:0x[0-9a-fA-F]+\s*\(DOWNLOAD|boot mode:\(1,",
    re.IGNORECASE,
)
_BROWNOUT_RE = re.compile(r"Brownout detector was triggered|BROWNOUT_(?:RESET|RST)", re.IGNORECASE)
_PANIC_RE = re.compile(r"Guru Meditation Error|Core\s+\d+\s+panic'ed", re.IGNORECASE)
_WDT_RE = re.compile(
    r"Task watchdog got triggered|TG[01]WDT_SYS_(?:RESET|RST)|RTCWDT_SYS_(?:RESET|RST)",
    re.IGNORECASE,
)

_ESP_ROM_CHIP_MAP: Dict[str, str] = {
    "esp32": "ESP32",
    "esp32s2": "ESP32-S2",
    "esp32s3": "ESP32-S3",
    "esp32c2": "ESP32-C2",
    "esp32c3": "ESP32-C3",
    "esp32c5": "ESP32-C5",
    "esp32c6": "ESP32-C6",
    "esp32c61": "ESP32-C61",
    "esp32h2": "ESP32-H2",
    "esp32p4": "ESP32-P4",
}

# 标准 ESP-AT 调试指令集（兼容 ESP-12F / ESP32-AT 固件）
ESP_AT_PRESET_SPECS: Tuple[Tuple[str, str, bool, bool], ...] = (
    ("AT · 连通测试", "AT", False, True),
    ("AT+GMR · 固件与芯片版本", "AT+GMR", False, True),
    ("AT+RST · 软件重启模块", "AT+RST", False, True),
    ("AT+CWMODE? · 查询 Wi-Fi 模式", "AT+CWMODE?", False, True),
    ("AT+CWLAP · 扫描 Wi-Fi 热点", "AT+CWLAP", False, True),
    ("AT+CIFSR · 查询 IP / MAC", "AT+CIFSR", False, True),
    ("AT+BLEINIT? · 查询 BLE 状态", "AT+BLEINIT?", False, True),
)


class EspResetMode(str, Enum):
    """ESP32 / ESP8266 硬件复位与进下载模式控制策略。"""

    AUTO = "auto"
    CLASSIC = "classic"
    USB_JTAG = "usb_jtag"


def normalize_esp_reset_mode(value: Any) -> EspResetMode:
    """将输入值规范化为 EspResetMode 枚举，未知输入回退为 AUTO。"""
    if isinstance(value, EspResetMode):
        return value
    cleaned = str(value).strip().lower() if value is not None else ""
    for mode in EspResetMode:
        if mode.value == cleaned:
            return mode
    return EspResetMode.AUTO


@dataclass(frozen=True)
class EspPortProfile:
    """串口底层芯片与 ESP32 复位策略自动识别结果。"""

    vid: Optional[int]
    pid: Optional[int]
    chip_hint: str
    display_description: str
    reset_mode: EspResetMode
    is_espressif: bool


def parse_vid_pid_from_hwid(hwid: str) -> Tuple[Optional[int], Optional[int]]:
    """从 pyserial hwid 字符串提取 (vid, pid)，兼容 USB VID:PID= 与 Windows VID_xxxx&PID_yyyy。"""
    if not hwid:
        return None, None
    m = _VID_PID_COLON_RE.search(hwid)
    if m is None:
        m = _VID_PID_WIN_RE.search(hwid)
    if m is None:
        return None, None
    return int(m.group(1), 16), int(m.group(2), 16)


def _is_generic_description(description: str) -> bool:
    base = _TRAILING_COM_RE.sub("", description).strip().lower()
    if base in _GENERIC_DESC_SET:
        return True
    if base.startswith("com") and base[3:].isdigit():
        return True
    return False


def identify_serial_hardware(
    description: str,
    hwid: str = "",
    *,
    vid: Optional[int] = None,
    pid: Optional[int] = None,
) -> EspPortProfile:
    """根据 VID/PID 与设备描述识别 Espressif 原生 USB 或常见 USB-UART 桥接芯片。"""
    raw_desc = (description or "").strip()
    parsed_vid, parsed_pid = parse_vid_pid_from_hwid(hwid)
    eff_vid = int(vid) if vid is not None else parsed_vid
    eff_pid = int(pid) if pid is not None else parsed_pid

    chip_hint = ""
    reset_mode = EspResetMode.CLASSIC
    is_espressif = False

    if eff_vid == ESPRESSIF_VID:
        is_espressif = True
        reset_mode = EspResetMode.USB_JTAG
        if eff_pid == 0x1001:
            chip_hint = "ESP32 原生 USB-Serial/JTAG (S3/C3/C5/C6/H2/P4)"
        elif eff_pid == 0x0002:
            chip_hint = "ESP32-S2 原生 USB-CDC"
        elif eff_pid == 0x0009:
            chip_hint = "ESP32-S3 原生 USB-OTG/CDC"
        elif eff_pid in _TINYUSB_PIDS:
            chip_hint = "ESP32 TinyUSB CDC (S2/S3/P4)"
        elif eff_pid is not None:
            chip_hint = f"Espressif 原生 USB (ESP32 系列 0x{eff_pid:04X})"
        else:
            chip_hint = "Espressif 原生 USB (ESP32 系列)"
    elif eff_vid is not None and eff_pid is not None:
        chip_hint = _BRIDGE_CHIP_TABLE.get((eff_vid, eff_pid), "")

    if not chip_hint:
        desc_low = raw_desc.lower()
        if "jtag" in desc_low and "esp" in desc_low:
            reset_mode = EspResetMode.USB_JTAG
            is_espressif = True
            chip_hint = "ESP32 原生 USB-Serial/JTAG (S3/C3/C5/C6/H2/P4)"
        elif "cp210" in desc_low:
            chip_hint = "CP210x USB-UART (ESP32/ESP8266 常用)"
        elif "ch340" in desc_low or "ch341" in desc_low:
            chip_hint = "CH340/CH341 USB-UART (ESP32/ESP-12F 常用)"
        elif "ch9102" in desc_low or "ch343" in desc_low:
            chip_hint = "WCH 高速 USB-UART (CH9102/CH343)"
        elif "ftdi" in desc_low or "ft232" in desc_low:
            chip_hint = "FTDI USB-UART"
        elif "pl2303" in desc_low:
            chip_hint = "PL2303 USB-UART"

    if chip_hint and _is_generic_description(raw_desc):
        display_desc = chip_hint
    elif is_espressif and chip_hint and "esp" not in raw_desc.lower():
        display_desc = f"{chip_hint} · {raw_desc}"
    else:
        display_desc = raw_desc

    return EspPortProfile(
        vid=eff_vid,
        pid=eff_pid,
        chip_hint=chip_hint,
        display_description=display_desc,
        reset_mode=reset_mode,
        is_espressif=is_espressif,
    )


def strip_ansi_bytes(data: bytes) -> bytes:
    """剔除字节流中的 ANSI CSI / OSC 转义序列（无 ESC 时零分配快速返回）。"""
    if not data or b"\x1b" not in data:
        return data
    cleaned = ANSI_OSC_BYTES_RE.sub(b"", data) if b"\x1b]" in data else data
    return ANSI_CSI_BYTES_RE.sub(b"", cleaned)


def strip_ansi_text(text: str) -> str:
    """剔除字符串中的 ANSI CSI / OSC 转义序列（无 ESC 时直接返回）。"""
    if not text or "\x1b" not in text:
        return text
    cleaned = ANSI_OSC_STR_RE.sub("", text) if "\x1b]" in text else text
    return ANSI_CSI_STR_RE.sub("", cleaned)


def keep_sgr_only_bytes(data: bytes) -> bytes:
    """保留 SGR 颜色控制序列 (\\x1b[...m)，剔除 OSC 与清屏/光标移动等非颜色 CSI 控制符。"""
    if not data or b"\x1b" not in data:
        return data

    def _keep_if_sgr(match: re.Match[bytes]) -> bytes:
        seq = match.group(0)
        return seq if seq.endswith(b"m") and ANSI_SGR_BYTES_RE.fullmatch(seq) else b""

    cleaned = ANSI_OSC_BYTES_RE.sub(b"", data) if b"\x1b]" in data else data
    return ANSI_CSI_BYTES_RE.sub(_keep_if_sgr, cleaned)


def strip_lone_esc_bytes(data: bytes) -> bytes:
    """清除不属于合法 SGR 颜色序列的孤立/截断 ESC (0x1B) 字节，防止正文被误判为二进制乱码。"""
    if not data or b"\x1b" not in data:
        return data
    return _LONE_ESC_NOT_SGR_BYTES_RE.sub(b"", data)


def split_incomplete_ansi_tail(data: bytes) -> Tuple[bytes, bytes]:
    """拆分末尾尚未接收完整的不完整 ANSI CSI / OSC 前缀，供流式解码跨包拼接。"""
    if not data or b"\x1b" not in data:
        return data, b""
    m = ANSI_TRAILING_INCOMPLETE_BYTES_RE.search(data)
    if m is None:
        return data, b""
    start = m.start()
    return data[:start], data[start:]


_SGR_COLOR_TAGS: Dict[int, str] = {
    2: "ansi_muted",
    30: "rx_body",
    90: "ansi_muted",
    31: "ansi_red",
    91: "ansi_red",
    32: "ansi_green",
    92: "ansi_green",
    33: "ansi_yellow",
    93: "ansi_yellow",
    34: "ansi_blue",
    94: "ansi_blue",
    35: "ansi_magenta",
    95: "ansi_magenta",
    36: "ansi_cyan",
    96: "ansi_cyan",
    37: "rx_body",
    97: "rx_body",
    39: "rx_body",
}


def parse_ansi_sgr_segments(
    text: str,
    initial_tag: str = "rx_body",
) -> Tuple[List[Tuple[str, str]], str]:
    """
    将含 ESP-IDF ANSI SGR 序列的字符串拆分为 `[(纯文本片段, tk_tag), ...]` 并返回末态 tag。
    支持标准/亮色 SGR、256 色 (`38;5;N`/`48;5;N`) 与 Truecolor (`38;2;R;G;B`/`48;2;R;G;B`) 跳过消费，
    非 SGR CSI 与 OSC 序列会被透明清除，不会把转义码打印到终端。
    """
    if not text:
        return [], initial_tag
    if "\x1b" not in text:
        return [(text, initial_tag)], initial_tag
    if "\x1b]" in text:
        text = ANSI_OSC_STR_RE.sub("", text)
        if not text:
            return [], initial_tag
        if "\x1b" not in text:
            return [(text, initial_tag)], initial_tag

    cur_tag = initial_tag
    bold = cur_tag == "ansi_bold"
    segments: List[Tuple[str, str]] = []
    pos = 0

    for m in _ANSI_TOKEN_STR_RE.finditer(text):
        start, end = m.span()
        if start > pos:
            segments.append((text[pos:start], cur_tag))
        params, inter, final_ch = m.group(1), m.group(2), m.group(3)
        if final_ch == "m" and not inter and not any(ch in params for ch in "<=>?"):
            raw_parts = params.split(";") if params else ["0"]
            i = 0
            while i < len(raw_parts):
                part = raw_parts[i]
                if ":" in part:
                    lead_s = part.split(":", 1)[0]
                    if lead_s == "38":
                        cur_tag = "ansi_bold" if bold else "rx_body"
                    i += 1
                    continue
                if not part:
                    code = 0
                elif part.isdigit():
                    code = int(part)
                else:
                    i += 1
                    continue

                if code in (38, 48, 58):
                    sub = raw_parts[i + 1] if (i + 1) < len(raw_parts) else ""
                    if code == 38:
                        cur_tag = "ansi_bold" if bold else "rx_body"
                    if sub == "5":
                        i += 3
                    elif sub == "2":
                        i += 5
                    else:
                        i += 1
                    continue

                if code == 0:
                    bold = False
                    cur_tag = "rx_body"
                elif code == 1:
                    bold = True
                    if cur_tag == "rx_body":
                        cur_tag = "ansi_bold"
                elif code == 22:
                    bold = False
                    if cur_tag == "ansi_bold":
                        cur_tag = "rx_body"
                elif code in _SGR_COLOR_TAGS:
                    mapped = _SGR_COLOR_TAGS[code]
                    if mapped == "rx_body" and bold:
                        cur_tag = "ansi_bold"
                    else:
                        cur_tag = mapped
                i += 1
        pos = end

    if pos < len(text):
        segments.append((text[pos:], cur_tag))
    return segments, cur_tag


_ESP_LEVEL_TAG_MAP: Dict[str, str] = {
    "E": "esp_err",
    "W": "esp_warn",
    "I": "esp_info",
    "D": "esp_debug",
    "V": "esp_verbose",
}
_ESP_BOOT_KEYWORDS: Tuple[str, ...] = (
    "waiting for download",
    "ESP-ROM:",
    "ets Jan",
    "ets Jun",
    "ets Jul",
    "boot:0x",
)
_ESP_ERR_KEYWORDS: Tuple[str, ...] = (
    "Guru Meditation Error",
    "panic'ed",
    "Backtrace:",
    "Brownout detector",
    "abort() was called",
    "Task watchdog got triggered",
)


def infer_esp_log_tag(line: str) -> Optional[str]:
    """针对未启用 CONFIG_LOG_COLORS 的 ESP-IDF 日志或核心启动/异常行推断终端语义配色标签。"""
    if not line:
        return None
    if len(line) >= 5 and line[0] in _ESP_LEVEL_TAG_MAP and line[1] == " " and line[2] == "(":
        close_idx = line.find(") ", 3, 18)
        if close_idx > 3 and line[3:close_idx].isdigit():
            return _ESP_LEVEL_TAG_MAP[line[0]]
    for kw in _ESP_ERR_KEYWORDS:
        if kw in line:
            return "esp_err"
    for kw in _ESP_BOOT_KEYWORDS:
        if kw in line:
            return "esp_boot"
    return None


def _format_esp_chip_name(raw_token: str) -> str:
    key = raw_token.strip().lower()
    if key in _ESP_ROM_CHIP_MAP:
        return _ESP_ROM_CHIP_MAP[key]
    if key.startswith("esp32") and len(key) > 5:
        return f"ESP32-{key[5:].upper()}"
    return raw_token.upper()


@dataclass(frozen=True)
class EspLogNotice:
    """从下位机实时串口日志中提取的高价值 ESP 运行态系统提示。"""

    kind: str
    level: str
    message_zh: str
    chip_name: str = ""


class EspLogDetector:
    """轻量级 ESP 运行时状态检测器（ROM 芯片识别 / 下载模式 / Panic / Brownout / WDT）。"""

    _MAX_BUF_CHARS: int = 2048

    def __init__(self, cooldown_s: float = 2.0) -> None:
        self._cooldown_s: float = max(0.0, float(cooldown_s))
        self._buf: str = ""
        self._last_emitted_at: Dict[str, float] = {}
        self._pending_download_emitted: bool = False

    def reset(self) -> None:
        """清空行缓冲与冷却计时。"""
        self._buf = ""
        self._last_emitted_at.clear()
        self._pending_download_emitted = False

    def _can_emit(self, kind: str, now_s: float) -> bool:
        prev = self._last_emitted_at.get(kind)
        if prev is not None and (now_s - prev) < self._cooldown_s:
            return False
        self._last_emitted_at[kind] = now_s
        return True

    def _inspect_line(
        self,
        line: str,
        now_s: float,
        out: List[EspLogNotice],
        *,
        skip_download: bool = False,
    ) -> None:
        if not line:
            return

        if (
            not skip_download
            and _DOWNLOAD_BOOT_RE.search(line) is not None
            and self._can_emit("download_mode", now_s)
        ):
            out.append(
                EspLogNotice(
                    kind="download_mode",
                    level="warn",
                    message_zh="检测到 ESP 芯片进入 ROM 下载模式（Waiting for Download），可直接烧录或点击「ESP 复位运行」恢复程序",
                )
            )

        rom_match = _ESP_ROM_RE.search(line)
        if rom_match is not None and self._can_emit("rom_boot", now_s):
            chip = _format_esp_chip_name(rom_match.group(1))
            out.append(
                EspLogNotice(
                    kind="rom_boot",
                    level="info",
                    message_zh=f"检测到 {chip} 启动 ROM 引导日志",
                    chip_name=chip,
                )
            )
        elif _ESP32_ETS_RE.search(line) is not None and self._can_emit("rom_boot", now_s):
            out.append(
                EspLogNotice(
                    kind="rom_boot",
                    level="info",
                    message_zh="检测到 ESP32 启动 ROM 引导日志",
                    chip_name="ESP32",
                )
            )
        elif _ESP8266_ETS_RE.search(line) is not None and self._can_emit("rom_boot", now_s):
            out.append(
                EspLogNotice(
                    kind="rom_boot",
                    level="info",
                    message_zh="检测到 ESP8266 / ESP-12F 启动 ROM 引导日志（ROM 默认波特率为 74880 bps）",
                    chip_name="ESP8266 / ESP-12F",
                )
            )

        if _BROWNOUT_RE.search(line) is not None and self._can_emit("brownout", now_s):
            out.append(
                EspLogNotice(
                    kind="brownout",
                    level="error",
                    message_zh="检测到 ESP 供电欠压复位 (Brownout)，请检查 USB 数据线或 3.3V/5V 供电能力",
                )
            )

        if _PANIC_RE.search(line) is not None and self._can_emit("panic", now_s):
            out.append(
                EspLogNotice(
                    kind="panic",
                    level="error",
                    message_zh="检测到 ESP 芯片异常重启 (Guru Meditation / Panic)，请在终端中排查异常原因与 Backtrace",
                )
            )

        if _WDT_RE.search(line) is not None and self._can_emit("wdt", now_s):
            out.append(
                EspLogNotice(
                    kind="wdt",
                    level="warn",
                    message_zh="检测到 ESP 看门狗复位 (WDT)，请检查下位机是否发生死循环或阻塞",
                )
            )

    def feed_bytes(
        self,
        chunk: bytes,
        *,
        now_s: Optional[float] = None,
    ) -> List[EspLogNotice]:
        """喂入原始串口接收字节块，返回新识别到的高价值 ESP 运行状态提示列表。"""
        if not chunk:
            return []
        # 纯二进制传感器帧快速跳过（无换行且以 0xAA 0x55 开头）
        if len(chunk) >= 2 and chunk[0] == 0xAA and chunk[1] == 0x55 and b"\n" not in chunk and b"\r" not in chunk:
            return []

        ts = time.time() if now_s is None else float(now_s)
        text = chunk.decode("utf-8", errors="ignore").replace("\r\n", "\n").replace("\r", "\n")
        if not text:
            return []

        self._buf += text
        if len(self._buf) > self._MAX_BUF_CHARS:
            self._buf = self._buf[-self._MAX_BUF_CHARS :]
            if "waiting for download" not in strip_ansi_text(self._buf).lower():
                self._pending_download_emitted = False

        notices: List[EspLogNotice] = []
        if "\n" in self._buf:
            lines = self._buf.split("\n")
            self._buf = lines[-1]
            for idx, ln in enumerate(lines[:-1]):
                clean_ln = strip_ansi_text(ln).strip()
                if idx == 0 and self._pending_download_emitted:
                    self._pending_download_emitted = False
                    self._inspect_line(clean_ln, ts, notices, skip_download=True)
                else:
                    self._inspect_line(clean_ln, ts, notices)

        # 即使最后一行暂未收到换行，也提前识别 waiting for download 提示（部分 ROM 输出无尾换行）
        if self._buf and not self._pending_download_emitted:
            clean_tail = strip_ansi_text(self._buf)
            if "waiting for download" in clean_tail.lower():
                self._inspect_line(clean_tail.strip(), ts, notices)
                self._pending_download_emitted = True

        return notices


def _make_line_setters(
    set_dtr: Callable[[bool], None],
    set_rts: Callable[[bool], None],
    *,
    usb_jtag_win_flush: bool,
) -> Tuple[Callable[[bool], None], Callable[[bool], None]]:
    cur_dtr = False

    def _dtr(val: bool) -> None:
        nonlocal cur_dtr
        cur_dtr = bool(val)
        set_dtr(cur_dtr)

    def _rts(val: bool) -> None:
        set_rts(bool(val))
        # Windows usbser.sys 对原生 USB-Serial/JTAG 单改 RTS 可能不立即下发 SET_CONTROL_LINE_STATE，
        # 紧随一次幂等 DTR 写入可强制刷新 CDC 控制包（与 esptool 官方实现一致）。
        if usb_jtag_win_flush:
            set_dtr(cur_dtr)

    return _dtr, _rts


def execute_esp_hard_reset(
    set_dtr: Callable[[bool], None],
    set_rts: Callable[[bool], None],
    *,
    mode: EspResetMode,
    pulse_s: float = 0.10,
    pre_delay_s: float = 0.05,
    is_windows: Optional[bool] = None,
) -> None:
    """
    执行 ESP 芯片硬件复位并正常运行（保持 GPIO0/GPIO9 高电平，脉冲拉低 EN）。
    自动区分经典双三极管串口桥与原生 USB-Serial/JTAG 复位时序。
    """
    win = (sys.platform == "win32") if is_windows is None else bool(is_windows)
    resolved = normalize_esp_reset_mode(mode)
    usb_flush = (resolved == EspResetMode.USB_JTAG) and win
    _dtr, _rts = _make_line_setters(set_dtr, set_rts, usb_jtag_win_flush=usb_flush)

    if resolved == EspResetMode.USB_JTAG:
        _rts(False)
        _dtr(False)
        if pre_delay_s > 0:
            time.sleep(pre_delay_s)
        _rts(True)
        if pulse_s > 0:
            time.sleep(pulse_s)
        _rts(False)
        return

    _dtr(False)
    _rts(True)
    if pulse_s > 0:
        time.sleep(pulse_s)
    _rts(False)


def execute_esp_bootloader_reset(
    set_dtr: Callable[[bool], None],
    set_rts: Callable[[bool], None],
    *,
    mode: EspResetMode,
    reset_delay_s: float = 0.10,
    boot_delay_s: float = 0.05,
    is_windows: Optional[bool] = None,
) -> None:
    """
    执行 ESP 芯片自动进入 ROM 下载模式 (Firmware Download Mode) 时序。
    - CLASSIC: 对齐 esptool ClassicReset (D0|R1|W0.1|D1|R0|W0.05|D0)
    - USB_JTAG: 对齐 esptool USBJTAGSerialReset（含 Windows usbser.sys DTR 刷新保护）
    """
    win = (sys.platform == "win32") if is_windows is None else bool(is_windows)
    resolved = normalize_esp_reset_mode(mode)
    usb_flush = (resolved == EspResetMode.USB_JTAG) and win
    _dtr, _rts = _make_line_setters(set_dtr, set_rts, usb_jtag_win_flush=usb_flush)

    if resolved == EspResetMode.USB_JTAG:
        _rts(False)
        _dtr(False)
        if reset_delay_s > 0:
            time.sleep(reset_delay_s)
        _dtr(True)
        _rts(False)
        if reset_delay_s > 0:
            time.sleep(reset_delay_s)
        _rts(True)
        _dtr(False)
        _rts(True)
        if reset_delay_s > 0:
            time.sleep(reset_delay_s)
        _dtr(False)
        _rts(False)
        return

    _dtr(False)
    _rts(True)
    if reset_delay_s > 0:
        time.sleep(reset_delay_s)
    _dtr(True)
    _rts(False)
    if boot_delay_s > 0:
        time.sleep(boot_delay_s)
    _dtr(False)
