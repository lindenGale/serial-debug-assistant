"""
L1-PC-024《串口调试助手上位机》核心数据模型、枚举与常量定义。

设计原则：
1. 本模块仅依赖 Python 标准库，作为整个 core/ 层的最底层基础（无任何外部或上层依赖）。
2. 所有跨线程/跨模块传递的数据结构尽量使用不可变 dataclass（frozen=True），避免并发读写竞态。
3. LogRecord.raw_bytes 作为接收/发送数据的“唯一数据源”（避坑5），严禁被解码结果覆盖。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum, IntEnum
from typing import Any, Optional, Tuple

# 二进制通信帧固定同步字与帧尾（见 PROTOCOL_AND_API.md 第 3.1 节）
FRAME_HEADER: bytes = b"\xAA\x55"
FRAME_TAIL: bytes = b"\x0D\x0A"
MAX_PAYLOAD_LEN: int = 240
VIRTUAL_MCU_PORT: str = "VIRTUAL-MCU"

# 默认 4 通道波形名称、物理单位与高对比度工业配色
DEFAULT_CHANNEL_NAMES: Tuple[str, str, str, str] = (
    "温度(℃)",
    "电压(V)",
    "转速(RPM)",
    "自定义CH4",
)
DEFAULT_CHANNEL_UNITS: Tuple[str, str, str, str] = ("℃", "V", "RPM", "")
DEFAULT_CHANNEL_COLORS: Tuple[str, str, str, str] = (
    "#D97757",
    "#6A9BCC",
    "#788C5D",
    "#C46686",
)
STANDARD_BAUDRATES: Tuple[int, ...] = (
    9600,
    19200,
    38400,
    57600,
    74880,
    115200,
    230400,
    460800,
    921600,
    1500000,
    2000000,
)


class TextEncoding(str, Enum):
    """串口文本收发支持的字符编码（避坑4：支持 UTF-8 与 GBK 无损切换）。"""

    UTF8 = "utf-8"
    GBK = "gbk"


class ProtocolMode(str, Enum):
    """协议解析模式：默认 AUTO 支持二进制帧与文本 CSV 无感混流。"""

    AUTO = "auto"
    BINARY = "binary"
    TEXT_CSV = "csv"


class FrameType(IntEnum):
    """冻结通信帧类型 ID（与下位机 CH32 / FPGA RISC-V 固件严格一致）。"""

    CMD_LED_CTRL = 0x01
    DATA_SENSOR_4CH = 0x02
    CMD_PING = 0x04
    CMD_SET_RATE = 0x05
    DATA_TEXT_LOG = 0x10
    RSP_LED_STATE = 0x81
    RSP_PONG = 0x84
    CSV_SENSOR_4CH = 0xF0  # 内部虚拟类型：表示由文本 CSV 解析得到的 4 通道样本


class LedAction(IntEnum):
    """上位机发往单片机的 LED 控制动作枚举。"""

    OFF = 0
    ON = 1
    TOGGLE = 2
    BLINK = 3


class LedMode(IntEnum):
    """单片机回传的当前 LED 工作模式（闭环回执）。"""

    OFF = 0
    ON = 1
    BLINK = 3


class SerialErrorKind(str, Enum):
    """串口底层异常分类（避坑1：将晦涩系统报错翻译为结构化类型与中文建议）。"""

    PORT_IN_USE = "port_in_use"
    PORT_NOT_FOUND = "port_not_found"
    DEVICE_DISCONNECTED = "device_disconnected"
    WRITE_TIMEOUT = "write_timeout"
    INVALID_CONFIG = "invalid_config"
    UNKNOWN = "unknown"


class EventKind(str, Enum):
    """SerialManager 放入有界事件队列的事件类型，由 UI 主线程定时拉取消费。"""

    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    RX_RAW = "rx_raw"              # payload: LogRecord
    TX_RAW = "tx_raw"              # payload: LogRecord
    FRAME = "frame"                # payload: ParsedFrame
    BAUD_WARNING = "baud_warning"  # payload: BaudWarning
    ERROR = "error"                # payload: SerialOperationError


@dataclass(frozen=True)
class PortInfo:
    """串口设备信息（同时兼容物理 COM 口、ESP32 原生/桥接芯片识别与虚拟单片机端口）。"""

    device: str            # 如 "COM3" 或 "VIRTUAL-MCU"
    description: str       # 面向用户的友好描述
    hwid: str = ""
    is_virtual: bool = False
    vid: Optional[int] = None
    pid: Optional[int] = None
    chip_hint: str = ""
    reset_mode_hint: str = "classic"
    is_espressif: bool = False

    @property
    def display_label(self) -> str:
        return f"{self.device} — {self.description}" if self.description else self.device


@dataclass
class SerialConfig:
    """串口打开配置参数。"""

    port: str
    baudrate: int = 115200
    bytesize: int = 8              # 5, 6, 7, 8
    parity: str = "N"              # "N", "E", "O", "M", "S"
    stopbits: float = 1.0          # 1.0, 1.5, 2.0
    timeout: float = 0.02          # 读超时(s)，短超时保证守护读线程能快速响应关闭
    protocol_mode: ProtocolMode = ProtocolMode.AUTO
    rtscts: bool = False           # 硬件流控 (RTS/CTS)
    dtr: Optional[bool] = None     # DTR 引脚初始电平（None 表示保持驱动默认状态，避免打开瞬间拉低触发单片机复位）
    rts: Optional[bool] = None     # RTS 引脚初始电平（未启用硬件流控且非 None 时生效）


@dataclass(frozen=True)
class LedState:
    """下位机 LED 闭环状态回执。"""

    led_on: bool
    mode: LedMode


@dataclass(frozen=True)
class SensorSample:
    """4 通道传感器实时采样点（用于数字仪表、实时示波器及波形录制回放）。"""

    timestamp_s: float                           # time.time() 秒级浮点时间戳
    channels: Tuple[float, float, float, float]  # (ch1, ch2, ch3, ch4)
    seq: Optional[int] = None                    # 二进制帧为 0..65535，CSV 为 None
    source: str = "binary"                       # "binary" | "csv" | "playback"
    elapsed_s: float = 0.0                       # 相对起始时间(s)，用于保存/回放


@dataclass(frozen=True)
class ParsedFrame:
    """协议解析器产出的标准结构化帧。"""

    frame_type: FrameType
    timestamp_s: float
    raw_bytes: bytes
    payload: bytes
    sensor: Optional[SensorSample] = None
    led_state: Optional[LedState] = None
    ping_id: Optional[int] = None
    rate_hz: Optional[int] = None
    text_log: Optional[str] = None


@dataclass(frozen=True)
class LogRecord:
    """
    收发日志记录。

    【官方避坑5 — 单一数据源原则】：
    raw_bytes 永久保存串口最原始的字节流，绝不在存储阶段提前转死为字符串。
    界面上无论如何反复切换 UTF-8 / GBK / HEX 显示，都直接从 raw_bytes 无损重渲染。
    """

    timestamp_s: float
    direction: str               # "RX" | "TX"
    raw_bytes: bytes             # 唯一真源（严禁覆盖）
    decoded_utf8_hint: str = ""  # 可选增量解码提示，切换编码时仍按 raw_bytes 重译


@dataclass
class ProtocolStats:
    """协议层实时健康统计（有效帧、CRC 错帧、同步错误与 uint16 序列号精确丢帧率）。"""

    valid_frames: int = 0
    binary_frames: int = 0
    csv_frames: int = 0
    crc_errors: int = 0
    tail_errors: int = 0
    sync_errors: int = 0
    received_sensor_frames: int = 0
    expected_sensor_frames: int = 0
    dropped_frames: int = 0
    last_seq: Optional[int] = None

    @property
    def drop_rate_percent(self) -> float:
        """按协议冻结公式计算丢帧率百分比（0.0 ~ 100.0）。"""
        if self.expected_sensor_frames <= 0:
            return 0.0
        return (self.dropped_frames / self.expected_sensor_frames) * 100.0

    def reset(self) -> None:
        """清零全部协议统计与序列号锚点。"""
        self.valid_frames = 0
        self.binary_frames = 0
        self.csv_frames = 0
        self.crc_errors = 0
        self.tail_errors = 0
        self.sync_errors = 0
        self.received_sensor_frames = 0
        self.expected_sensor_frames = 0
        self.dropped_frames = 0
        self.last_seq = None

    def snapshot(self) -> "ProtocolStats":
        """返回一份独立的浅拷贝快照，供 UI 线程无锁安全读取。"""
        return ProtocolStats(
            valid_frames=self.valid_frames,
            binary_frames=self.binary_frames,
            csv_frames=self.csv_frames,
            crc_errors=self.crc_errors,
            tail_errors=self.tail_errors,
            sync_errors=self.sync_errors,
            received_sensor_frames=self.received_sensor_frames,
            expected_sensor_frames=self.expected_sensor_frames,
            dropped_frames=self.dropped_frames,
            last_seq=self.last_seq,
        )


@dataclass
class TrafficStats:
    """通信总流量与队列健康统计快照。"""

    tx_bytes: int = 0
    rx_bytes: int = 0
    tx_frames: int = 0
    queue_dropped_events: int = 0
    protocol: ProtocolStats = field(default_factory=ProtocolStats)


@dataclass(frozen=True)
class BaudWarning:
    """波特率失配检测告警负载（避坑2）。"""

    timestamp_s: float
    reason_zh: str
    garble_ratio: float
    suggested_baudrates: Tuple[int, ...] = (9600, 74880, 115200, 921600)


class SerialOperationError(Exception):
    """
    面向用户的结构化串口异常（避坑1）。

    底层 pyserial / OS 异常都会被拦截并翻译为本异常，附带清晰的中文故障说明与排查建议，
    确保 UI 绝不因串口占用、无权限或热拔插而闪退。
    """

    def __init__(
        self,
        kind: SerialErrorKind,
        port: str,
        message_zh: str,
        suggestion_zh: str = "",
        raw_error: Optional[Exception] = None,
    ) -> None:
        super().__init__(message_zh)
        self.kind: SerialErrorKind = kind
        self.port: str = port
        self.message_zh: str = message_zh
        self.suggestion_zh: str = suggestion_zh
        self.raw_error: Optional[Exception] = raw_error


@dataclass(frozen=True)
class SerialEvent:
    """底层通信引擎与 UI 线程之间的统一异步事件信封。"""

    kind: EventKind
    timestamp_s: float
    payload: Any = None
    session_id: int = 0
