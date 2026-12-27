"""
L1-PC-024《串口调试助手上位机》串口底层抽象与多线程通信调度引擎。

本模块是系统通信中枢，承担以下核心工程职责与官方避坑防线：
- 【架构解耦】：定义 BaseTransport 抽象基类，让真实物理串口（RealSerialTransport）与
  虚拟单片机（sim_and_tests.VirtualMCUTransport）共享完全一致的读写接口，core/ 零反向依赖。
- 【官方避坑1 — 串口占用/无权限/热拔插崩溃】：统一捕获 pyserial/OS 底层异常并翻译为带
  中文故障原因与解决建议的 SerialOperationError；读线程检测到热拔插断线时自动收尾，
  发射 ERROR + DISCONNECTED 事件，绝不让 UI 闪退。
- 【官方避坑2 — 波特率失配检测】：读线程每收到一块字节流即送入 BaudMismatchDetector，
  异常时异步发射 BAUD_WARNING 事件驱动界面琥珀色告警横幅。
- 【官方避坑3 — 高速流防溢出与 UI 防卡死】：独立守护读线程（serial-rx-worker）批量抽干
  操作系统内核串口缓冲，推入基于高低优先级双 collections.deque + threading.Lock 实现的
  有界线程安全事件队列（默认总上限 4096）；高优先级状态事件严格 FIFO 永不被低优先级数据事件
  挤掉，队列满时对低优先级队列直接 popleft() 实现 O(1) 非阻塞淘汰并累计 queue_dropped_events，
  永不阻塞 IO 线程，UI 通过 poll_events() 解耦消费。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
import collections
import re
import threading
import time
from typing import Callable, Deque, Dict, List, Optional, Tuple

try:
    import serial
    from serial import SerialException
    try:
        from serial import SerialTimeoutException
    except ImportError:
        class SerialTimeoutException(SerialException):  # type: ignore[no-redef]
            pass
    from serial.tools import list_ports

    HAS_PYSERIAL: bool = True
except ImportError:
    serial = None  # type: ignore[assignment]
    list_ports = None  # type: ignore[assignment]

    class SerialException(OSError):  # type: ignore[no-redef]
        """pyserial 缺失时的兼容异常占位类型。"""

    class SerialTimeoutException(SerialException):  # type: ignore[no-redef]
        """pyserial 缺失时的写超时兼容异常占位类型。"""

    HAS_PYSERIAL = False

from core.codec import (
    BaudMismatchDetector,
    IncrementalTextDecoder,
    decode_bytes,
    encode_text,
    parse_hex_string,
)
from core.esp32_support import (
    EspResetMode,
    execute_esp_bootloader_reset,
    execute_esp_hard_reset,
    identify_serial_hardware,
    normalize_esp_reset_mode,
)
from core.models import (
    EventKind,
    LedAction,
    LogRecord,
    PortInfo,
    ProtocolMode,
    SerialConfig,
    SerialErrorKind,
    SerialEvent,
    SerialOperationError,
    TextEncoding,
    TrafficStats,
)
from core.protocol import (
    ProtocolParser,
    build_led_ctrl_frame,
    build_ping_frame,
    build_set_rate_frame,
)

# 高优先级控制/告警事件：队列满载丢弃时优先保护这些事件不被低优先级原始日志挤掉
_HIGH_PRIORITY_EVENTS = frozenset(
    {
        EventKind.CONNECTED,
        EventKind.DISCONNECTED,
        EventKind.ERROR,
        EventKind.BAUD_WARNING,
    }
)

_BYTESIZE_MAP: Dict[int, int] = {
    5: serial.FIVEBITS if HAS_PYSERIAL else 5,
    6: serial.SIXBITS if HAS_PYSERIAL else 6,
    7: serial.SEVENBITS if HAS_PYSERIAL else 7,
    8: serial.EIGHTBITS if HAS_PYSERIAL else 8,
}

_PARITY_MAP: Dict[str, str] = {
    "N": serial.PARITY_NONE if HAS_PYSERIAL else "N",
    "E": serial.PARITY_EVEN if HAS_PYSERIAL else "E",
    "O": serial.PARITY_ODD if HAS_PYSERIAL else "O",
    "M": serial.PARITY_MARK if HAS_PYSERIAL else "M",
    "S": serial.PARITY_SPACE if HAS_PYSERIAL else "S",
}

_STOPBITS_MAP: Dict[float, float] = {
    1.0: serial.STOPBITS_ONE if HAS_PYSERIAL else 1.0,
    1.5: serial.STOPBITS_ONE_POINT_FIVE if HAS_PYSERIAL else 1.5,
    2.0: serial.STOPBITS_TWO if HAS_PYSERIAL else 2.0,
}

_PORT_NUM_RE = re.compile(r"(\d+)$")


def _natural_port_sort_key(device: str) -> Tuple[str, int, str]:
    """按 COM 口数字序号自然排序（如 COM2 排在 COM10 前面）。"""
    m = _PORT_NUM_RE.search(device)
    if m:
        prefix = device[: m.start()].upper()
        return (prefix, int(m.group(1)), device)
    return (device.upper(), -1, device)


def _translate_serial_exception(
    port: str,
    exc: Exception,
    *,
    during_io: bool = False,
) -> SerialOperationError:
    """
    将 pyserial / Windows / POSIX 底层串口异常翻译为面向用户的中文 SerialOperationError（避坑1）。
    """
    if isinstance(exc, SerialOperationError):
        return exc

    # 收集当前异常与嵌套 cause/context 的文本及系统错误码，确保准确识别 Windows 报错
    chain: List[BaseException] = []
    cur: Optional[BaseException] = exc
    seen_ids = set()
    while cur is not None and id(cur) not in seen_ids and len(chain) < 8:
        seen_ids.add(id(cur))
        chain.append(cur)
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None)

    combined_msg = " | ".join(str(item) for item in chain).lower()
    errnos = {getattr(item, "errno", None) for item in chain}
    winerrors = {getattr(item, "winerror", None) for item in chain}

    # 0. 参数配置无效
    if isinstance(exc, ValueError):
        return SerialOperationError(
            kind=SerialErrorKind.INVALID_CONFIG,
            port=port,
            message_zh=f"串口 {port} 参数配置无效：{exc}",
            suggestion_zh="请检查波特率（正整数）、数据位（5/6/7/8）、校验位（N/E/O/M/S）和停止位（1/1.5/2）。",
            raw_error=exc,
        )

    # 1. 写数据超时（最高优先，非设备断线，端口保持打开，不触发意外断开）
    if (
        isinstance(exc, SerialTimeoutException)
        or any(isinstance(item, SerialTimeoutException) for item in chain)
        or "write timeout" in combined_msg
    ):
        return SerialOperationError(
            kind=SerialErrorKind.WRITE_TIMEOUT,
            port=port,
            message_zh=f"串口 {port} 发送数据超时（端口保持连接，未断开）。",
            suggestion_zh="请适当减少单次发送字节数、核对波特率（如 9600 bps 线速较慢）或检查下位机是否阻塞接收/启用了硬件流控。",
            raw_error=exc,
        )

    # 2. 通信途中热拔插或设备掉线（必须在 PORT_IN_USE / PORT_NOT_FOUND 之前判定！
    #    Windows 上 ClearCommError / WinError 22 / 31 属于 PermissionError(errno=13)，
    #    若先判 PermissionError 会误判为 PORT_IN_USE，导致真实硬件自动重连与断线收尾失效）
    if (
        during_io
        or bool(winerrors & {22, 31, 433, 995, 1167})
        or any(
            kw in combined_msg
            for kw in (
                "clearcommerror",
                "disconnected",
                "device has been removed",
                "device does not recognize",
                "没有连接到系统上的设备",
                "i/o error",
                "input/output error",
                "port is not open",
                "attempting to use a port that is not open",
            )
        )
    ):
        return SerialOperationError(
            kind=SerialErrorKind.DEVICE_DISCONNECTED,
            port=port,
            message_zh=f"串口 {port} 通信意外中断（设备可能已拔出、松动或供电掉电）。",
            suggestion_zh="请重新插紧 USB 数据线，点击“刷新端口”后再重新打开串口。",
            raw_error=exc,
        )

    # 3. 串口被占用或权限不足（打开阶段：PermissionError / errno=13 / WinError 5 / 拒绝访问）
    if (
        isinstance(exc, PermissionError)
        or 13 in errnos
        or 5 in winerrors
        or any(
            kw in combined_msg
            for kw in (
                "permissionerror",
                "permission denied",
                "access is denied",
                "拒绝访问",
                "resource busy",
                "device or resource busy",
                "busy",
                "in use",
                "占用",
            )
        )
    ):
        return SerialOperationError(
            kind=SerialErrorKind.PORT_IN_USE,
            port=port,
            message_zh=f"串口 {port} 打开失败：端口可能已被其他程序占用或权限不足。",
            suggestion_zh="请关闭其他串口调试助手、IDE 串口监视器或烧录软件后，点击“刷新端口”重试。",
            raw_error=exc,
        )

    # 4. 端口不存在（打开阶段：FileNotFoundError / errno=2 / WinError 2 / 系统找不到指定的文件）
    if (
        isinstance(exc, FileNotFoundError)
        or 2 in errnos
        or 2 in winerrors
        or any(
            kw in combined_msg
            for kw in (
                "filenotfounderror",
                "cannot find the file",
                "系统找不到指定的文件",
                "找不到指定的文件",
                "no such file",
                "does not exist",
                "not found",
                "could not open port",
            )
        )
    ):
        return SerialOperationError(
            kind=SerialErrorKind.PORT_NOT_FOUND,
            port=port,
            message_zh=f"串口 {port} 不存在或设备未插入。",
            suggestion_zh=(
                "请检查 USB 转 TTL/单片机接线与 CH340/CP2102 驱动，点击“刷新端口”；"
                "无硬件时可选择 VIRTUAL-MCU 体验完整闭环仿真。"
            ),
            raw_error=exc,
        )

    # 5. 兜底未知串口异常
    return SerialOperationError(
        kind=SerialErrorKind.UNKNOWN,
        port=port,
        message_zh=f"串口 {port} 操作异常：{exc}",
        suggestion_zh="请检查串口线缆、驱动与参数设置，点击“刷新端口”后重试。",
        raw_error=exc,
    )


def _validate_serial_config(config: SerialConfig) -> None:
    """校验 SerialConfig 合法性，非法时抛出 SerialOperationError(INVALID_CONFIG)。"""
    if not isinstance(config.port, str) or not config.port.strip():
        raise SerialOperationError(
            kind=SerialErrorKind.INVALID_CONFIG,
            port="",
            message_zh="串口号不能为空。",
            suggestion_zh="请先从端口下拉列表中选择一个物理 COM 口或 VIRTUAL-MCU。",
        )
    if not isinstance(config.baudrate, int) or config.baudrate <= 0:
        raise SerialOperationError(
            kind=SerialErrorKind.INVALID_CONFIG,
            port=config.port,
            message_zh=f"波特率配置无效：{config.baudrate}（必须为正整数）。",
            suggestion_zh="请选择常用波特率（如 9600、115200、921600）或输入合法正整数。",
        )
    if config.bytesize not in _BYTESIZE_MAP:
        raise SerialOperationError(
            kind=SerialErrorKind.INVALID_CONFIG,
            port=config.port,
            message_zh=f"数据位配置无效：{config.bytesize}（仅支持 5、6、7、8）。",
            suggestion_zh="常规串口设备请保持默认的 8 数据位。",
        )
    if str(config.parity).upper() not in _PARITY_MAP:
        raise SerialOperationError(
            kind=SerialErrorKind.INVALID_CONFIG,
            port=config.port,
            message_zh=f"校验位配置无效：{config.parity!r}（仅支持 N/E/O/M/S）。",
            suggestion_zh="常规单片机默认使用无校验（N）。",
        )
    if float(config.stopbits) not in _STOPBITS_MAP:
        raise SerialOperationError(
            kind=SerialErrorKind.INVALID_CONFIG,
            port=config.port,
            message_zh=f"停止位配置无效：{config.stopbits}（仅支持 1、1.5、2）。",
            suggestion_zh="常规单片机默认使用 1 停止位。",
        )


class BaseTransport(ABC):
    """硬件串口与虚拟单片机的统一底层传输抽象（解耦 core 与 sim_and_tests）。"""

    @property
    @abstractmethod
    def port_name(self) -> str:
        ...

    @property
    @abstractmethod
    def is_open(self) -> bool:
        ...

    @property
    @abstractmethod
    def in_waiting(self) -> int:
        ...

    @abstractmethod
    def open(self) -> None:
        ...

    @abstractmethod
    def close(self) -> None:
        ...

    @abstractmethod
    def read(self, size: int = 1) -> bytes:
        ...

    @abstractmethod
    def write(self, data: bytes) -> int:
        ...

    def set_dtr(self, state: bool) -> None:
        """控制 DTR 调制解调器信号线（默认空操作，兼容虚拟单片机与测试桩）。"""
        pass

    def set_rts(self, state: bool) -> None:
        """控制 RTS 调制解调器信号线（默认空操作，兼容虚拟单片机与测试桩）。"""
        pass


class RealSerialTransport(BaseTransport):
    """基于 pyserial.Serial 的物理串口封装，负责将底层异常翻译为 SerialOperationError。"""

    def __init__(self, config: SerialConfig) -> None:
        self._config: SerialConfig = config
        self._ser: Optional[serial.Serial] = None

    @property
    def port_name(self) -> str:
        return self._config.port

    @property
    def is_open(self) -> bool:
        return bool(self._ser is not None and self._ser.is_open)

    @property
    def in_waiting(self) -> int:
        if not self.is_open or self._ser is None:
            return 0
        try:
            return int(self._ser.in_waiting)
        except (SerialException, OSError) as exc:
            raise _translate_serial_exception(
                self._config.port, exc, during_io=True
            ) from exc

    def open(self) -> None:
        _validate_serial_config(self._config)
        if self.is_open:
            return
        if not HAS_PYSERIAL or serial is None:
            raise SerialOperationError(
                kind=SerialErrorKind.UNKNOWN,
                port=self._config.port,
                message_zh="当前 Python 环境未安装 pyserial 库，无法打开物理串口（内置 VIRTUAL-MCU 虚拟单片机仍可正常使用）。",
                suggestion_zh="请在命令行运行：pip install pyserial",
            )
        need_preopen_lines = (self._config.dtr is not None) or (
            not self._config.rtscts and self._config.rts is not None
        )
        parity_key = str(self._config.parity).upper()
        serial_kwargs = {
            "port": self._config.port,
            "baudrate": int(self._config.baudrate),
            "bytesize": _BYTESIZE_MAP[self._config.bytesize],
            "parity": _PARITY_MAP[parity_key],
            "stopbits": _STOPBITS_MAP[float(self._config.stopbits)],
            "timeout": max(0.005, float(self._config.timeout)),
            "write_timeout": 0.1,
            "rtscts": bool(self._config.rtscts),
        }

        try:
            ser = None
            used_deferred_open = False
            if need_preopen_lines:
                try:
                    candidate = serial.Serial()
                except TypeError:
                    candidate = None

                if candidate is not None and callable(getattr(candidate, "open", None)):
                    ser = candidate
                    ser.port = serial_kwargs["port"]
                    ser.baudrate = serial_kwargs["baudrate"]
                    ser.bytesize = serial_kwargs["bytesize"]
                    ser.parity = serial_kwargs["parity"]
                    ser.stopbits = serial_kwargs["stopbits"]
                    ser.timeout = serial_kwargs["timeout"]
                    ser.write_timeout = serial_kwargs["write_timeout"]
                    ser.rtscts = serial_kwargs["rtscts"]
                    # 在 ser.open() 打开操作系统句柄前预设 DTR/RTS 初始电平，彻底消除打开瞬间 HIGH→LOW 脉冲
                    if self._config.dtr is not None:
                        try:
                            ser.dtr = bool(self._config.dtr)
                        except (SerialException, OSError, AttributeError, ValueError):
                            pass
                    if not self._config.rtscts and self._config.rts is not None:
                        try:
                            ser.rts = bool(self._config.rts)
                        except (SerialException, OSError, AttributeError, ValueError):
                            pass
                    ser.open()
                    used_deferred_open = True
                elif candidate is not None:
                    try:
                        if getattr(candidate, "is_open", False):
                            candidate.close()
                    except Exception:
                        pass

            if not used_deferred_open:
                ser = serial.Serial(**serial_kwargs)
                # 仅在显式指定 dtr / rts (非 None) 时应用初始电平；默认 None 保持驱动原有状态，避免打开瞬间拉低触发 Arduino/CH340/CP2102 复位
                if self._config.dtr is not None:
                    try:
                        ser.dtr = bool(self._config.dtr)
                    except (SerialException, OSError, AttributeError, ValueError):
                        pass
                if not self._config.rtscts and self._config.rts is not None:
                    try:
                        ser.rts = bool(self._config.rts)
                    except (SerialException, OSError, AttributeError, ValueError):
                        pass

            self._ser = ser
        except Exception as exc:
            self._ser = None
            raise _translate_serial_exception(
                self._config.port, exc, during_io=False
            ) from exc

    def close(self) -> None:
        ser = self._ser
        self._ser = None
        if ser is not None:
            try:
                if ser.is_open:
                    ser.close()
            except Exception:
                # 关闭阶段容忍热拔插引发的底层清理异常，保证幂等安全退出
                pass

    def read(self, size: int = 1) -> bytes:
        ser = self._ser
        if ser is None or not ser.is_open:
            raise SerialOperationError(
                kind=SerialErrorKind.DEVICE_DISCONNECTED,
                port=self._config.port,
                message_zh=f"串口 {self._config.port} 未打开，无法读取数据。",
                suggestion_zh="请先打开串口再读取。",
            )
        try:
            data = ser.read(max(1, int(size)))
            return bytes(data)
        except (SerialException, OSError) as exc:
            raise _translate_serial_exception(
                self._config.port, exc, during_io=True
            ) from exc

    def write(self, data: bytes) -> int:
        ser = self._ser
        if ser is None or not ser.is_open:
            raise SerialOperationError(
                kind=SerialErrorKind.DEVICE_DISCONNECTED,
                port=self._config.port,
                message_zh=f"串口 {self._config.port} 未打开，无法发送数据。",
                suggestion_zh="请先打开串口再发送数据。",
            )
        try:
            written = ser.write(data)
            return int(written) if written is not None else len(data)
        except (SerialException, OSError) as exc:
            raise _translate_serial_exception(
                self._config.port, exc, during_io=True
            ) from exc

    def set_dtr(self, state: bool) -> None:
        flag = bool(state)
        ser = self._ser
        if ser is None or not ser.is_open:
            self._config.dtr = flag
            return
        try:
            ser.dtr = flag
            self._config.dtr = flag
        except (SerialException, OSError) as exc:
            raise _translate_serial_exception(
                self._config.port, exc, during_io=True
            ) from exc

    def set_rts(self, state: bool) -> None:
        flag = bool(state)
        ser = self._ser
        if ser is None or not ser.is_open:
            self._config.rts = flag
            return
        try:
            ser.rts = flag
            self._config.rts = flag
        except (SerialException, OSError) as exc:
            raise _translate_serial_exception(
                self._config.port, exc, during_io=True
            ) from exc


def _build_physical_port_info(item: Any) -> PortInfo:
    """将 pyserial comports 项封装为带 Espressif/桥接芯片画像的 PortInfo。"""
    profile = identify_serial_hardware(
        item.description or item.device,
        item.hwid or "",
        vid=getattr(item, "vid", None),
        pid=getattr(item, "pid", None),
    )
    return PortInfo(
        device=item.device,
        description=profile.display_description or item.device,
        hwid=item.hwid or "",
        is_virtual=False,
        vid=profile.vid,
        pid=profile.pid,
        chip_hint=profile.chip_hint,
        reset_mode_hint=profile.reset_mode.value,
        is_espressif=profile.is_espressif,
    )


class SerialManager:
    """线程安全的串口调度中心：守护读线程 + 协议解析 + 避坑检测 + 有界事件队列。"""

    def __init__(self, max_queue_size: int = 4096) -> None:
        self._max_queue_size: int = max(1, int(max_queue_size))
        # 【官方避坑3】：高低优先级双 deque + 共用 threading.Lock 实现 O(1) 有界事件队列（默认总上限 4096）
        self._high_priority_queue: Deque[SerialEvent] = collections.deque()
        self._low_priority_queue: Deque[SerialEvent] = collections.deque()
        self._queue_lock: threading.Lock = threading.Lock()
        self._state_lock: threading.RLock = threading.RLock()
        self._tx_lock: threading.Lock = threading.Lock()

        # 已注册虚拟端口表：port_name -> (description, factory)
        self._virtual_registry: Dict[
            str, Tuple[str, Callable[[SerialConfig], BaseTransport]]
        ] = {}
        self._port_profiles: Dict[str, PortInfo] = {}

        self._transport: Optional[BaseTransport] = None
        self._config: Optional[SerialConfig] = None
        self._rx_thread: Optional[threading.Thread] = None
        self._stop_event: threading.Event = threading.Event()

        self._protocol_mode: ProtocolMode = ProtocolMode.AUTO
        self._text_encoding: TextEncoding = TextEncoding.UTF8
        self._parser: ProtocolParser = ProtocolParser(mode=self._protocol_mode)
        self._text_decoder: IncrementalTextDecoder = IncrementalTextDecoder(
            encoding=self._text_encoding
        )
        self._baud_detector: BaudMismatchDetector = BaudMismatchDetector()

        self._tx_bytes: int = 0
        self._rx_bytes: int = 0
        self._tx_frames: int = 0
        self._queue_dropped_events: int = 0
        self._ping_seq: int = 0
        self._session_id: int = 0

    @property
    def session_id(self) -> int:
        """当前串口连接会话单调递增 ID（每次 open()/close() 递增，用于隔离跨会话异步事件）。"""
        with self._state_lock:
            return self._session_id

    def _drain_event_queue(self) -> None:
        """同步清空高低优先级两个事件队列中的旧会话残留事件。"""
        with self._queue_lock:
            self._high_priority_queue.clear()
            self._low_priority_queue.clear()

    def register_virtual_transport(
        self,
        port_name: str,
        description: str,
        factory: Callable[[SerialConfig], BaseTransport],
    ) -> None:
        """注册虚拟设备（如 'VIRTUAL-MCU'），使其自动出现在 list_ports() 顶部并支持 open()。"""
        with self._state_lock:
            self._virtual_registry[port_name] = (description, factory)

    def list_ports(self) -> List[PortInfo]:
        """扫描本机所有物理 COM 口（pyserial）并合并已注册虚拟端口（虚拟端口置顶）。"""
        ports: List[PortInfo] = []
        seen_names = set()

        with self._state_lock:
            virtual_items = list(self._virtual_registry.items())

        for port_name, (desc, _factory) in virtual_items:
            ports.append(
                PortInfo(
                    device=port_name,
                    description=desc,
                    hwid="VIRTUAL-SIM",
                    is_virtual=True,
                )
            )
            seen_names.add(port_name)

        physical: List[PortInfo] = []
        if HAS_PYSERIAL and list_ports is not None:
            try:
                for item in list_ports.comports():
                    if item.device in seen_names:
                        continue
                    physical.append(_build_physical_port_info(item))
            except Exception:
                # 极端驱动异常时仍保证返回已注册虚拟端口，不崩溃 UI
                pass

        physical.sort(key=lambda p: _natural_port_sort_key(p.device))
        with self._state_lock:
            self._port_profiles = {p.device: p for p in physical}
        ports.extend(physical)
        return ports

    def get_port_info(self, port_name: str) -> Optional[PortInfo]:
        """返回最近一次扫描缓存的物理端口识别信息（无缓存返回 None）。"""
        with self._state_lock:
            return self._port_profiles.get(port_name)

    def _refresh_port_profile(self, port_name: str) -> Optional[PortInfo]:
        """按需刷新单个物理串口的硬件画像缓存（避免同口换板沿用旧缓存）。"""
        if not port_name:
            return None
        with self._state_lock:
            if port_name in self._virtual_registry:
                return None
        if HAS_PYSERIAL and list_ports is not None:
            try:
                for item in list_ports.comports():
                    if item.device == port_name:
                        info = _build_physical_port_info(item)
                        with self._state_lock:
                            self._port_profiles[port_name] = info
                        return info
            except Exception:
                pass
        return self.get_port_info(port_name)

    @property
    def is_connected(self) -> bool:
        with self._state_lock:
            return bool(self._transport is not None and self._transport.is_open)

    @property
    def current_config(self) -> Optional[SerialConfig]:
        with self._state_lock:
            return self._config

    @property
    def active_transport(self) -> Optional[BaseTransport]:
        with self._state_lock:
            return self._transport

    @property
    def protocol_mode(self) -> ProtocolMode:
        with self._state_lock:
            return self._protocol_mode

    def set_protocol_mode(self, mode: ProtocolMode) -> None:
        """动态切换协议解析模式（AUTO / BINARY / TEXT_CSV）。"""
        with self._state_lock:
            self._protocol_mode = mode
            self._parser.set_mode(mode)
            if self._config is not None:
                self._config.protocol_mode = mode
            self._baud_detector.reset()

    def set_text_encoding(self, encoding: TextEncoding) -> None:
        """动态切换文本解码编码（UTF-8 / GBK），供增量解码与波特率失配检测使用。"""
        with self._state_lock:
            self._text_encoding = encoding
            self._text_decoder.set_encoding(encoding)
            self._baud_detector.reset()

    def set_dtr(self, state: bool) -> None:
        """动态控制当前活动串口的 DTR 信号线电平，并同步更新当前会话配置。"""
        flag = bool(state)
        with self._state_lock:
            transport = self._transport
            config = self._config
            port_name = config.port if config is not None else ""

        if transport is None or not transport.is_open:
            return

        with self._tx_lock:
            try:
                transport.set_dtr(flag)
            except Exception as exc:
                raise _translate_serial_exception(
                    port_name, exc, during_io=True
                ) from exc

        with self._state_lock:
            if self._config is config and self._config is not None:
                self._config.dtr = flag

    def set_rts(self, state: bool) -> None:
        """动态控制当前活动串口的 RTS 信号线电平，并同步更新当前会话配置。"""
        flag = bool(state)
        with self._state_lock:
            transport = self._transport
            config = self._config
            port_name = config.port if config is not None else ""

        if transport is None or not transport.is_open:
            return

        with self._tx_lock:
            try:
                transport.set_rts(flag)
            except Exception as exc:
                raise _translate_serial_exception(
                    port_name, exc, during_io=True
                ) from exc

        with self._state_lock:
            if self._config is config and self._config is not None:
                self._config.rts = flag

    def _resolve_esp_reset_mode(
        self,
        mode: EspResetMode | str,
        port_name: str,
        transport: BaseTransport,
    ) -> EspResetMode:
        normalized = normalize_esp_reset_mode(mode)
        if normalized in (EspResetMode.CLASSIC, EspResetMode.USB_JTAG):
            return normalized

        transport_hint = getattr(transport, "esp_reset_mode_hint", None)
        if transport_hint is not None:
            hinted = normalize_esp_reset_mode(transport_hint)
            if hinted != EspResetMode.AUTO:
                return hinted

        profile = self._refresh_port_profile(port_name)

        if profile is not None and (
            profile.reset_mode_hint == EspResetMode.USB_JTAG.value
            or profile.is_espressif
        ):
            return EspResetMode.USB_JTAG
        return EspResetMode.CLASSIC

    def _run_esp_reset_sequence(
        self,
        *,
        enter_bootloader: bool,
        mode: EspResetMode | str,
        pulse_s: float,
        pre_delay_s: float,
    ) -> EspResetMode:
        with self._state_lock:
            transport = self._transport
            config = self._config
            port_name = config.port if config is not None else ""

        if transport is None or not transport.is_open:
            raise SerialOperationError(
                kind=SerialErrorKind.DEVICE_DISCONNECTED,
                port=port_name,
                message_zh="串口尚未连接，无法执行 ESP 硬件复位/下载模式控制。",
                suggestion_zh="请先选择 ESP 开发板串口并点击「打开串口」。",
            )
        if config is not None and config.rtscts:
            raise SerialOperationError(
                kind=SerialErrorKind.INVALID_CONFIG,
                port=port_name,
                message_zh="当前已启用 RTS/CTS 硬件流控，无法通过 RTS 线控制 ESP 芯片复位。",
                suggestion_zh="请关闭串口并取消勾选「RTS/CTS 流控」后重新打开再重试。",
            )

        resolved_mode = self._resolve_esp_reset_mode(mode, port_name, transport)

        def _ensure_transport_active() -> None:
            with self._state_lock:
                active = self._transport is transport and transport.is_open
            if not active:
                raise SerialOperationError(
                    kind=SerialErrorKind.DEVICE_DISCONNECTED,
                    port=port_name,
                    message_zh=f"串口 {port_name} 已关闭，ESP 复位时序已中止。",
                    suggestion_zh="如需重试请重新打开串口。",
                )

        def _checked_set_dtr(flag: bool) -> None:
            _ensure_transport_active()
            transport.set_dtr(flag)

        def _checked_set_rts(flag: bool) -> None:
            _ensure_transport_active()
            transport.set_rts(flag)

        with self._tx_lock:
            try:
                if enter_bootloader:
                    execute_esp_bootloader_reset(
                        _checked_set_dtr,
                        _checked_set_rts,
                        mode=resolved_mode,
                        reset_delay_s=pulse_s,
                        boot_delay_s=pre_delay_s,
                    )
                else:
                    execute_esp_hard_reset(
                        _checked_set_dtr,
                        _checked_set_rts,
                        mode=resolved_mode,
                        pulse_s=pulse_s,
                        pre_delay_s=pre_delay_s,
                    )
                _ensure_transport_active()
            except SerialOperationError as err:
                setattr(err, "resolved_reset_mode", resolved_mode)
                raise
            except Exception as exc:
                translated = _translate_serial_exception(
                    port_name, exc, during_io=True
                )
                setattr(translated, "resolved_reset_mode", resolved_mode)
                raise translated from exc

        with self._state_lock:
            if self._config is config and self._config is not None:
                self._config.dtr = False
                self._config.rts = False
        return resolved_mode

    def esp_reset_chip(
        self,
        mode: EspResetMode | str = EspResetMode.AUTO,
        *,
        pulse_s: float = 0.10,
        pre_delay_s: float = 0.05,
    ) -> EspResetMode:
        """执行 ESP32 / ESP8266 硬件硬复位重启用户程序，返回实际采用的复位时序策略。"""
        return self._run_esp_reset_sequence(
            enter_bootloader=False,
            mode=mode,
            pulse_s=pulse_s,
            pre_delay_s=pre_delay_s,
        )

    def esp_enter_bootloader(
        self,
        mode: EspResetMode | str = EspResetMode.AUTO,
        *,
        reset_delay_s: float = 0.10,
        boot_delay_s: float = 0.05,
    ) -> EspResetMode:
        """执行 ESP32 / ESP8266 自动进入 ROM 下载模式时序，返回实际采用的复位时序策略。"""
        return self._run_esp_reset_sequence(
            enter_bootloader=True,
            mode=mode,
            pulse_s=reset_delay_s,
            pre_delay_s=boot_delay_s,
        )

    def _enqueue_event(self, event: SerialEvent) -> None:
        """
        将事件推入基于高低优先级双 collections.deque + threading.Lock 实现的有界事件队列
        （【官方避坑3】O(1) 队列防溢出核心实现）：
        - 正常情况下（高/低优先级队列总长 < max_queue_size）O(1) 直接入对应队列；
        - 高优先级事件（CONNECTED / DISCONNECTED / ERROR / BAUD_WARNING）严格 FIFO 入
          _high_priority_queue，永不被低优先级数据事件挤掉；
        - 队列满时绝不阻塞 IO 读线程：优先从 _low_priority_queue.popleft() 执行 O(1) 非阻塞
          淘汰最旧低优先级事件并累计 queue_dropped_events；
        - 若全部槽位均已被高优先级事件占满（_low_priority_queue 为空）：新到低优先级事件直接
          丢弃；新到高优先级事件淘汰最旧高优先级事件，保持总容量严格有界且均 O(1)。
        """
        is_high = event.kind in _HIGH_PRIORITY_EVENTS
        dropped_inc = 0
        with self._queue_lock:
            total_len = len(self._high_priority_queue) + len(self._low_priority_queue)
            if total_len < self._max_queue_size:
                if is_high:
                    self._high_priority_queue.append(event)
                else:
                    self._low_priority_queue.append(event)
                return

            if is_high:
                if self._low_priority_queue:
                    self._low_priority_queue.popleft()
                    dropped_inc = 1
                    self._high_priority_queue.append(event)
                else:
                    self._high_priority_queue.popleft()
                    dropped_inc = 1
                    self._high_priority_queue.append(event)
            else:
                if self._low_priority_queue:
                    self._low_priority_queue.popleft()
                    dropped_inc = 1
                    self._low_priority_queue.append(event)
                else:
                    # 高优先级队列已占满全部容量：直接丢弃低优先级数据事件，绝不挤掉高优状态事件
                    dropped_inc = 1

        if dropped_inc:
            with self._state_lock:
                self._queue_dropped_events += dropped_inc

    def open(
        self,
        config: SerialConfig,
        transport: Optional[BaseTransport] = None,
    ) -> None:
        """
        打开串口并启动守护读线程。
        若显式传入 transport，则直接使用之（便于自动化测试注入）；
        否则若 config.port 在已注册虚拟表中则调用对应 factory；
        否则创建 RealSerialTransport(config)。
        失败时统一抛出 SerialOperationError（绝不抛出未处理原始系统异常）。
        """
        _validate_serial_config(config)

        if self.is_connected or self._transport is not None:
            self.close()

        chosen_transport: BaseTransport
        if transport is not None:
            chosen_transport = transport
        else:
            with self._state_lock:
                virtual_entry = self._virtual_registry.get(config.port)
            if virtual_entry is not None:
                _desc, factory = virtual_entry
                try:
                    chosen_transport = factory(config)
                except Exception as exc:
                    raise _translate_serial_exception(
                        config.port, exc, during_io=False
                    ) from exc
            else:
                chosen_transport = RealSerialTransport(config)

        try:
            chosen_transport.open()
        except Exception as exc:
            try:
                chosen_transport.close()
            except Exception:
                pass
            raise _translate_serial_exception(
                config.port, exc, during_io=False
            ) from exc

        with self._state_lock:
            self._session_id += 1
            active_session_id = self._session_id
            self._transport = chosen_transport
            self._config = config
            self._protocol_mode = config.protocol_mode
            self._parser.set_mode(config.protocol_mode)
            self._parser.reset()
            self._tx_bytes = 0
            self._rx_bytes = 0
            self._tx_frames = 0
            self._queue_dropped_events = 0
            self._text_decoder.reset()
            self._baud_detector.reset()
            self._stop_event.clear()

            rx_thread = threading.Thread(
                target=self._rx_loop,
                args=(chosen_transport, config.port, active_session_id),
                name="serial-rx-worker",
                daemon=True,
            )
            self._rx_thread = rx_thread

        # 物理串口打开前按需刷新当前端口画像缓存，保证热拔插同 COM 口换板后状态栏与复位识别实时准确
        with self._state_lock:
            is_virtual_port = config.port in self._virtual_registry
        if not is_virtual_port:
            self._refresh_port_profile(config.port)

        # 排空旧会话残留事件，先推入 CONNECTED 再启动后台读线程，确保 CONNECTED 严格属于当前会话且早于首帧
        self._drain_event_queue()
        self._enqueue_event(
            SerialEvent(
                kind=EventKind.CONNECTED,
                timestamp_s=time.time(),
                payload=config,
                session_id=active_session_id,
            )
        )
        rx_thread.start()

    def close(self) -> None:
        """安全停止读线程并关闭底层传输，递增会话 ID、排空旧队列并发射 DISCONNECTED 事件（幂等可重入）。"""
        with self._state_lock:
            transport = self._transport
            rx_thread = self._rx_thread
            port_name = self._config.port if self._config is not None else ""
            if transport is None:
                self._config = None
                self._stop_event.set()
                self._session_id += 1
                self._drain_event_queue()
                return
            self._transport = None
            self._config = None
            self._rx_thread = None
            self._stop_event.set()

        try:
            transport.close()
        except Exception:
            pass

        if rx_thread is not None and rx_thread is not threading.current_thread():
            rx_thread.join(timeout=1.5)

        with self._state_lock:
            self._session_id += 1
            close_session_id = self._session_id

        self._drain_event_queue()
        self._enqueue_event(
            SerialEvent(
                kind=EventKind.DISCONNECTED,
                timestamp_s=time.time(),
                payload=port_name,
                session_id=close_session_id,
            )
        )

    def _handle_unexpected_disconnect(
        self,
        transport: BaseTransport,
        port_name: str,
        err: SerialOperationError,
        *,
        session_id: Optional[int] = None,
    ) -> None:
        """读/写线程捕获热拔插掉线时的统一清理逻辑：安全关口并发射 ERROR + DISCONNECTED。"""
        with self._state_lock:
            if self._transport is not transport:
                return
            active_sid = self._session_id if session_id is None else int(session_id)
            self._transport = None
            self._config = None
            self._rx_thread = None
            self._stop_event.set()

        try:
            transport.close()
        except Exception:
            pass

        now_s = time.time()
        self._enqueue_event(
            SerialEvent(
                kind=EventKind.ERROR,
                timestamp_s=now_s,
                payload=err,
                session_id=active_sid,
            )
        )
        self._enqueue_event(
            SerialEvent(
                kind=EventKind.DISCONNECTED,
                timestamp_s=now_s,
                payload=port_name,
                session_id=active_sid,
            )
        )

    def _rx_loop(
        self,
        transport: BaseTransport,
        port_name: str,
        session_id: int = 0,
    ) -> None:
        """
        后台守护读线程主循环（【官方避坑3】与【官方避坑1】核心执行体）。

        每次优先按 in_waiting 批量抽干操作系统缓冲区（避免 1 字节 1 次系统调用导致溢出），
        随后完成增量中文解码、协议帧解析与波特率失配检测，全部封装为 SerialEvent 推入队列。
        """
        while not self._stop_event.is_set():
            t0 = time.monotonic()
            try:
                if not transport.is_open:
                    if not self._stop_event.is_set():
                        err = SerialOperationError(
                            kind=SerialErrorKind.DEVICE_DISCONNECTED,
                            port=port_name,
                            message_zh=f"串口 {port_name} 底层连接已断开。",
                            suggestion_zh="请检查设备连接后重新打开串口。",
                        )
                        self._handle_unexpected_disconnect(
                            transport, port_name, err, session_id=session_id
                        )
                    return

                waiting = transport.in_waiting
                read_size = max(1, min(int(waiting), 4096)) if waiting > 0 else 1
                chunk = transport.read(read_size)

                # 若抽完一批后内核缓冲仍有积压，顺手合并再抽干一次（上限 16KB），防止高速流丢包
                if chunk and transport.is_open:
                    extra_waiting = transport.in_waiting
                    if extra_waiting > 0:
                        extra = transport.read(min(int(extra_waiting), 16384))
                        if extra:
                            chunk += extra
            except Exception as exc:
                if self._stop_event.is_set():
                    return
                err = _translate_serial_exception(port_name, exc, during_io=True)
                self._handle_unexpected_disconnect(
                    transport, port_name, err, session_id=session_id
                )
                return

            if not chunk:
                # 防止无阻塞虚拟/测试传输层在空闲时把单核 CPU 跑满 100%
                if (time.monotonic() - t0) < 0.001:
                    self._stop_event.wait(0.002)
                continue

            now_s = time.time()
            with self._state_lock:
                if (
                    self._stop_event.is_set()
                    or self._transport is not transport
                    or self._session_id != session_id
                ):
                    return
                self._rx_bytes += len(chunk)
                decoded_hint = self._text_decoder.feed(chunk)
                prev_valid = self._parser.stats.valid_frames
                prev_sync_err = self._parser.stats.sync_errors
                prev_crc_err = self._parser.stats.crc_errors
                frames = self._parser.feed(chunk, timestamp_s=now_s)
                valid_delta = self._parser.stats.valid_frames - prev_valid
                sync_err_delta = self._parser.stats.sync_errors - prev_sync_err
                crc_err_delta = self._parser.stats.crc_errors - prev_crc_err
                # 若帧头+长度+帧尾均精准对齐（sync_err_delta == 0）仅出现 CRC 错帧，
                # 说明波特率本身完全同步、仅发生了载荷比特翻转，不应把二进制帧误判为波特率乱码。
                framed_sync_delta = (
                    valid_delta + crc_err_delta
                    if (crc_err_delta > 0 and sync_err_delta == 0)
                    else valid_delta
                )
                warning = self._baud_detector.inspect(
                    chunk,
                    protocol_mode=self._protocol_mode,
                    encoding=self._text_encoding,
                    valid_frames_delta=framed_sync_delta,
                    sync_errors_delta=sync_err_delta,
                    now_s=now_s,
                )

            # 1. 原始字节日志事件（raw_bytes 作为唯一真源永久保留）
            record = LogRecord(
                timestamp_s=now_s,
                direction="RX",
                raw_bytes=chunk,
                decoded_utf8_hint=decoded_hint,
            )
            self._enqueue_event(
                SerialEvent(
                    kind=EventKind.RX_RAW,
                    timestamp_s=now_s,
                    payload=record,
                    session_id=session_id,
                )
            )

            # 2. 解析出的协议帧事件
            for frame in frames:
                self._enqueue_event(
                    SerialEvent(
                        kind=EventKind.FRAME,
                        timestamp_s=now_s,
                        payload=frame,
                        session_id=session_id,
                    )
                )

            # 3. 波特率失配检测告警事件
            if warning is not None:
                self._enqueue_event(
                    SerialEvent(
                        kind=EventKind.BAUD_WARNING,
                        timestamp_s=now_s,
                        payload=warning,
                        session_id=session_id,
                    )
                )

    def send_bytes(self, data: bytes) -> int:
        """线程安全发送原始字节，更新 tx_bytes 并发射 TX_RAW 事件；未连接时抛出 SerialOperationError。"""
        with self._state_lock:
            transport = self._transport
            port_name = self._config.port if self._config is not None else ""
            encoding = self._text_encoding
            active_session_id = self._session_id

        if transport is None or not transport.is_open:
            raise SerialOperationError(
                kind=SerialErrorKind.DEVICE_DISCONNECTED,
                port=port_name,
                message_zh="串口尚未连接，无法发送数据。",
                suggestion_zh="请先选择端口并点击“打开串口”。",
            )

        payload = bytes(data)
        if not payload:
            return 0

        with self._tx_lock:
            try:
                written = transport.write(payload)
                actual_written = max(
                    0,
                    min(
                        len(payload),
                        int(written) if written is not None else len(payload),
                    ),
                )
            except Exception as exc:
                err = _translate_serial_exception(port_name, exc, during_io=True)
                if err.kind == SerialErrorKind.DEVICE_DISCONNECTED:
                    self._handle_unexpected_disconnect(
                        transport, port_name, err, session_id=active_session_id
                    )
                raise err from exc

        if actual_written > 0:
            with self._state_lock:
                self._tx_bytes += actual_written
                self._tx_frames += 1

            now_s = time.time()
            written_bytes = payload[:actual_written]
            record = LogRecord(
                timestamp_s=now_s,
                direction="TX",
                raw_bytes=written_bytes,
                decoded_utf8_hint=decode_bytes(written_bytes, encoding),
            )
            self._enqueue_event(
                SerialEvent(
                    kind=EventKind.TX_RAW,
                    timestamp_s=now_s,
                    payload=record,
                    session_id=active_session_id,
                )
            )

        if actual_written < len(payload):
            raise SerialOperationError(
                kind=SerialErrorKind.WRITE_TIMEOUT,
                port=port_name,
                message_zh=(
                    f"串口 {port_name} 发送未完全写入：实际写出 "
                    f"{actual_written}/{len(payload)} 字节（端口保持连接）。"
                ),
                suggestion_zh="请检查波特率、硬件流控（RTS/CTS）或降低单次发送字节数。",
            )

        return actual_written

    def send_text(
        self,
        text: str,
        encoding: TextEncoding = TextEncoding.UTF8,
        append_crlf: bool = False,
    ) -> int:
        """将文本按指定编码（UTF-8/GBK）编码后发送，返回实际写入字节数。"""
        raw = encode_text(text, encoding=encoding, append_crlf=append_crlf)
        return self.send_bytes(raw)

    def send_hex(self, hex_text: str) -> int:
        """严格校验并解析 HEX 字符串后发送（非法时抛出 HexValidationError）。"""
        raw = parse_hex_string(hex_text)
        return self.send_bytes(raw)

    def send_led_ctrl(self, action: LedAction, blink_period_ms: int = 500) -> int:
        """发送 0x01 CMD_LED_CTRL 闭环控制帧，返回写入字节数。"""
        frame = build_led_ctrl_frame(action, blink_period_ms=blink_period_ms)
        return self.send_bytes(frame)

    def send_ping(self, ping_id: Optional[int] = None) -> int:
        """发送 0x04 CMD_PING 探测帧，并返回本次使用的 ping_id（方便调用方配对计算 RTT）。"""
        if ping_id is None:
            with self._state_lock:
                self._ping_seq = (self._ping_seq + 1) & 0xFFFFFFFF
                if self._ping_seq == 0:
                    self._ping_seq = 1
                pid = self._ping_seq
        else:
            pid = int(ping_id) & 0xFFFFFFFF

        frame = build_ping_frame(pid)
        self.send_bytes(frame)
        return pid

    def send_set_rate(self, rate_hz: int) -> int:
        """发送 0x05 CMD_SET_RATE 采样率设置帧（限幅 1..1000 Hz），返回写入字节数。"""
        frame = build_set_rate_frame(rate_hz)
        return self.send_bytes(frame)

    def poll_events(self, max_items: int = 200) -> List[SerialEvent]:
        """非阻塞批量取出事件队列（优先排空高优先级队列，再按序拉取低优先级队列）。"""
        events: List[SerialEvent] = []
        limit = max(0, int(max_items))
        if limit == 0:
            return events
        with self._queue_lock:
            while self._high_priority_queue and len(events) < limit:
                events.append(self._high_priority_queue.popleft())
            while self._low_priority_queue and len(events) < limit:
                events.append(self._low_priority_queue.popleft())
        return events

    def get_stats(self) -> TrafficStats:
        """返回线程安全的流量与协议健康统计快照。"""
        with self._state_lock:
            return TrafficStats(
                tx_bytes=self._tx_bytes,
                rx_bytes=self._rx_bytes,
                tx_frames=self._tx_frames,
                queue_dropped_events=self._queue_dropped_events,
                protocol=self._parser.stats.snapshot(),
            )

    def reset_stats(self) -> None:
        """清零 TX/RX 计数、队列丢弃计数与协议帧统计。"""
        with self._state_lock:
            self._tx_bytes = 0
            self._rx_bytes = 0
            self._tx_frames = 0
            self._queue_dropped_events = 0
            self._parser.stats.reset()
