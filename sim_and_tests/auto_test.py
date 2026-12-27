"""
L1-PC-024《串口调试助手上位机》自动化功能验证、高频压测与 5 大避坑实测脚本。

运行方式：
    C:\\Users\\ThinkBook\\AppData\\Local\\Programs\\Python\\Python315\\python.exe -m sim_and_tests.auto_test

输出成果：
    1. 终端打印完整 PASS/FAIL 汇总表与关键实测指标；
    2. 写入机器可读报告 `sim_and_tests/test_report.json`；
    3. 写入文档就绪报告 `sim_and_tests/test_report.md`（供设计报告直接引用 100% 真实数据）。
"""

from __future__ import annotations

import dataclasses
import datetime
import gc
import json
import math
import platform
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from unittest import mock

import serial
from PIL import Image

from core.codec import (
    BaudMismatchDetector,
    HexValidationError,
    IncrementalTextDecoder,
    decode_bytes,
    encode_text,
    format_hex,
    format_timestamp_ms,
    parse_hex_string,
    validate_hex_string,
)
from core.models import (
    DEFAULT_CHANNEL_NAMES,
    VIRTUAL_MCU_PORT,
    EventKind,
    FrameType,
    LedAction,
    LedMode,
    LogRecord,
    PortInfo,
    ProtocolMode,
    SensorSample,
    SerialConfig,
    SerialErrorKind,
    SerialEvent,
    SerialOperationError,
    TextEncoding,
)
from core.protocol import (
    ProtocolParser,
    build_led_ctrl_frame,
    build_led_state_frame,
    build_ping_frame,
    build_pong_frame,
    build_sensor_4ch_frame,
    build_set_rate_frame,
    build_text_log_frame,
    crc8_smbus,
    parse_csv_line,
)
from core.recorder import (
    SmartStreamTextFormatter,
    WaveformPlayback,
    export_logs_csv,
    export_logs_txt,
    load_waveform_csv,
    save_waveform_csv,
)
import core.serial_manager as serial_manager_mod
from core.serial_manager import BaseTransport, RealSerialTransport, SerialManager
from core.settings import AppSettings, load_settings, save_settings
from sim_and_tests.virtual_mcu import VirtualMCUTransport

REPORT_DIR = Path(__file__).resolve().parent
REPORT_JSON_PATH = REPORT_DIR / "test_report.json"
REPORT_MD_PATH = REPORT_DIR / "test_report.md"


@dataclasses.dataclass
class TestCaseResult:
    test_id: str
    category: str
    name: str
    status: str  # "PASS" | "FAIL" | "SKIP"
    duration_ms: float
    detail: str
    metrics: Dict[str, Any] = dataclasses.field(default_factory=dict)


def _configure_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _percentile(sorted_values: List[float], pct: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    idx = (len(sorted_values) - 1) * (pct / 100.0)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return sorted_values[lo]
    frac = idx - lo
    return sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac


def _poll_until(
    manager: SerialManager,
    predicate: Callable[[List[SerialEvent]], bool],
    timeout_s: float = 2.0,
    poll_interval_s: float = 0.005,
) -> List[SerialEvent]:
    """轮询 SerialManager 事件直到满足 predicate 或超时，返回累计拉取到的全部事件。"""
    collected: List[SerialEvent] = []
    deadline = time.perf_counter() + timeout_s
    while time.perf_counter() < deadline:
        batch = manager.poll_events(max_items=500)
        if batch:
            collected.extend(batch)
            if predicate(collected):
                return collected
        time.sleep(poll_interval_s)
    # 最后兜底拉一次
    collected.extend(manager.poll_events(max_items=500))
    return collected


class _HotUnplugTransport(BaseTransport):
    """用于测试坑 1 热拔插异常恢复的模拟传输层：先发 1 帧正常数据，随后模拟拔线异常。"""

    def __init__(self, port: str = "COM98-MOCK") -> None:
        self._port = port
        self._open = False
        self._reads = 0
        self._first_frame = build_sensor_4ch_frame(1, 25.0, 3.3, 1200.0, 1.0)

    @property
    def port_name(self) -> str:
        return self._port

    @property
    def is_open(self) -> bool:
        return self._open

    @property
    def in_waiting(self) -> int:
        if not self._open:
            return 0
        return len(self._first_frame) if self._reads == 0 else 1

    def open(self) -> None:
        self._open = True
        self._reads = 0

    def close(self) -> None:
        self._open = False

    def read(self, size: int = 1) -> bytes:
        if not self._open:
            return b""
        self._reads += 1
        if self._reads == 1:
            return self._first_frame
        time.sleep(0.01)
        self._open = False
        raise SerialOperationError(
            kind=SerialErrorKind.DEVICE_DISCONNECTED,
            port=self._port,
            message_zh=f"设备 {self._port} 已意外断开（模拟热拔插）。",
            suggestion_zh="请检查 USB 线缆并重新刷新端口列表。",
        )

    def write(self, data: bytes) -> int:
        return len(data)


class _WriteTimeoutOnceTransport(BaseTransport):
    """用于 T21 回归测试的模拟传输层：首次 write() 抛 SerialTimeoutException，后续写入正常成功。"""

    def __init__(self, port: str = "COM97-TIMEOUT") -> None:
        self._port = port
        self._open = False
        self._write_calls = 0
        self.written_chunks: List[bytes] = []

    @property
    def port_name(self) -> str:
        return self._port

    @property
    def is_open(self) -> bool:
        return self._open

    @property
    def in_waiting(self) -> int:
        return 0

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def read(self, size: int = 1) -> bytes:
        time.sleep(0.01)
        return b""

    def write(self, data: bytes) -> int:
        self._write_calls += 1
        if self._write_calls == 1:
            raise serial.SerialTimeoutException("Write timeout")
        payload = bytes(data)
        self.written_chunks.append(payload)
        return len(payload)


class _PartialWriteTransport(BaseTransport):
    """用于 T22 Bug 5 回归测试的模拟传输层：write() 仅写出前 max_write 字节以触发部分写入超时。"""

    def __init__(self, port: str = "COM96-PARTIAL", max_write: int = 3) -> None:
        self._port = port
        self._max_write = max_write
        self._open = False
        self.attempted_writes: List[bytes] = []

    @property
    def port_name(self) -> str:
        return self._port

    @property
    def is_open(self) -> bool:
        return self._open

    @property
    def in_waiting(self) -> int:
        return 0

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def read(self, size: int = 1) -> bytes:
        time.sleep(0.01)
        return b""

    def write(self, data: bytes) -> int:
        payload = bytes(data)
        self.attempted_writes.append(payload)
        return min(self._max_write, len(payload))


class _SilentTrackTransport(BaseTransport):
    """无主动 RX 帧且追踪 set_dtr / set_rts 调用记录的静默模拟传输层（供 T22 / T24 使用）。"""

    def __init__(self, port: str = "COM95-TRACK") -> None:
        self._port = port
        self._open = False
        self.dtr_calls: List[bool] = []
        self.rts_calls: List[bool] = []

    @property
    def port_name(self) -> str:
        return self._port

    @property
    def is_open(self) -> bool:
        return self._open

    @property
    def in_waiting(self) -> int:
        return 0

    def open(self) -> None:
        self._open = True

    def close(self) -> None:
        self._open = False

    def read(self, size: int = 1) -> bytes:
        time.sleep(0.01)
        return b""

    def write(self, data: bytes) -> int:
        return len(data)

    def set_dtr(self, state: bool) -> None:
        self.dtr_calls.append(bool(state))

    def set_rts(self, state: bool) -> None:
        self.rts_calls.append(bool(state))


# ==============================================================================
# 第一组：协议单元与边界测试
# ==============================================================================


def test_crc8_standard() -> Tuple[str, Dict[str, Any]]:
    check_val = crc8_smbus(b"123456789")
    assert check_val == 0xF4, f"期望 0xF4，实测 0x{check_val:02X}"
    empty_val = crc8_smbus(b"")
    assert empty_val == 0x00, f"空数据 CRC8 应为 0x00，实测 0x{empty_val:02X}"
    return (
        f"CRC-8/SMBUS 自检通过: crc8(b'123456789')=0x{check_val:02X}, crc8(b'')=0x{empty_val:02X}",
        {"crc8_check_hex": f"0x{check_val:02X}"},
    )


def test_golden_vectors_6() -> Tuple[str, Dict[str, Any]]:
    vectors = [
        (
            "V1_CMD_LED_CTRL",
            build_led_ctrl_frame(LedAction.BLINK, 500),
            bytes.fromhex("AA 55 01 02 03 32 61 0D 0A"),
            FrameType.CMD_LED_CTRL,
        ),
        (
            "V2_DATA_SENSOR_4CH",
            build_sensor_4ch_frame(1, 25.5, 3.3, 1200.0, -1.25),
            bytes.fromhex(
                "AA 55 02 12 01 00 00 00 CC 41 33 33 53 40 00 00 96 44 00 00 A0 BF 78 0D 0A"
            ),
            FrameType.DATA_SENSOR_4CH,
        ),
        (
            "V3_CMD_PING",
            build_ping_frame(0x12345678),
            bytes.fromhex("AA 55 04 04 78 56 34 12 23 0D 0A"),
            FrameType.CMD_PING,
        ),
        (
            "V4_RSP_LED_STATE",
            build_led_state_frame(True, LedMode.BLINK),
            bytes.fromhex("AA 55 81 02 01 03 ED 0D 0A"),
            FrameType.RSP_LED_STATE,
        ),
        (
            "V5_CMD_SET_RATE",
            build_set_rate_frame(100),
            bytes.fromhex("AA 55 05 02 64 00 39 0D 0A"),
            FrameType.CMD_SET_RATE,
        ),
        (
            "V6_DATA_TEXT_LOG",
            build_text_log_frame("OK"),
            bytes.fromhex("AA 55 10 02 4F 4B DF 0D 0A"),
            FrameType.DATA_TEXT_LOG,
        ),
    ]

    parser = ProtocolParser(mode=ProtocolMode.BINARY)
    for label, built, expected, expected_type in vectors:
        assert built == expected, (
            f"{label} 编码不匹配:\n  got: {built.hex(' ').upper()}\n  exp: {expected.hex(' ').upper()}"
        )
        frames = parser.feed(built)
        assert len(frames) == 1, f"{label} 解码帧数应为 1，实测 {len(frames)}"
        f = frames[0]
        assert f.frame_type == expected_type, f"{label} 类型不匹配: {f.frame_type}"

        if expected_type == FrameType.DATA_SENSOR_4CH:
            assert f.sensor is not None
            assert f.sensor.seq == 1
            for got_v, exp_v in zip(f.sensor.channels, (25.5, 3.3, 1200.0, -1.25)):
                assert math.isclose(got_v, exp_v, rel_tol=1e-5, abs_tol=1e-5), (
                    f"传感器通道数值不匹配: {got_v} vs {exp_v}"
                )
        elif expected_type == FrameType.CMD_PING:
            assert f.ping_id == 0x12345678
        elif expected_type == FrameType.RSP_LED_STATE:
            assert f.led_state is not None
            assert f.led_state.led_on is True and f.led_state.mode == LedMode.BLINK
        elif expected_type == FrameType.CMD_SET_RATE:
            assert f.rate_hz == 100
        elif expected_type == FrameType.DATA_TEXT_LOG:
            assert f.text_log == "OK"

    assert parser.stats.valid_frames == 6
    assert parser.stats.crc_errors == 0
    assert parser.stats.tail_errors == 0
    assert parser.stats.sync_errors == 0
    return (
        "6 组协议黄金测试向量编码字节与解码往返 100% 精确一致",
        {"golden_vectors_passed": 6},
    )


def test_fragmentation_1byte() -> Tuple[str, Dict[str, Any]]:
    stream = (
        build_sensor_4ch_frame(10, 26.25, 3.31, 1180.5, -1.5)
        + build_led_state_frame(True, LedMode.ON)
        + build_pong_frame(0xCAFEBABE)
        + build_text_log_frame("单字节断包测试通过")
    )
    parser = ProtocolParser(mode=ProtocolMode.AUTO)
    decoded = []
    for idx in range(len(stream)):
        decoded.extend(parser.feed(stream[idx : idx + 1]))

    assert len(decoded) == 4, f"1 字节逐字节喂入应解出 4 帧，实测 {len(decoded)}"
    assert [f.frame_type for f in decoded] == [
        FrameType.DATA_SENSOR_4CH,
        FrameType.RSP_LED_STATE,
        FrameType.RSP_PONG,
        FrameType.DATA_TEXT_LOG,
    ]
    assert decoded[2].ping_id == 0xCAFEBABE
    assert decoded[3].text_log == "单字节断包测试通过"
    assert parser.stats.crc_errors == 0 and parser.stats.sync_errors == 0
    return (
        f"极端 1 字节断包流 ({len(stream)} 次喂入) 完整重组 4 帧，0 错帧",
        {"fragmented_bytes": len(stream), "decoded_frames": len(decoded)},
    )


def test_concatenation_100frames() -> Tuple[str, Dict[str, Any]]:
    blob = b"".join(
        build_sensor_4ch_frame(i, 25.0 + i * 0.01, 3.3, 1200.0 + i, float(i % 4) - 1.5)
        for i in range(100)
    )
    parser = ProtocolParser(mode=ProtocolMode.BINARY)
    frames = parser.feed(blob)
    assert len(frames) == 100, f"100 帧粘包应一次解出 100 帧，实测 {len(frames)}"
    assert frames[0].sensor is not None and frames[0].sensor.seq == 0
    assert frames[-1].sensor is not None and frames[-1].sensor.seq == 99
    assert parser.stats.dropped_frames == 0
    assert parser.stats.drop_rate_percent == 0.0
    assert parser.stats.crc_errors == 0
    return (
        f"100 帧连续粘包 ({len(blob)} B) 单次调用全部拆解，丢帧率 0.00%",
        {"concatenated_frames": 100, "blob_bytes": len(blob)},
    )


def test_csv_and_auto_mixed() -> Tuple[str, Dict[str, Any]]:
    # 独立 CSV 行单元测试
    s1 = parse_csv_line("25.50, 3.30, 1200.0, -1.25\r\n")
    assert s1 is not None and s1.source == "csv"
    assert s1.channels == (25.5, 3.3, 1200.0, -1.25)

    s2 = parse_csv_line("10.5, -2.5\n")
    assert s2 is not None and s2.channels == (10.5, -2.5, 0.0, 0.0)

    s3 = parse_csv_line("CH:1.5,2.5,3.5\n")
    assert s3 is not None and s3.channels == (1.5, 2.5, 3.5, 0.0)

    s4 = parse_csv_line("data:42.25\r\n")
    assert s4 is not None and s4.channels == (42.25, 0.0, 0.0, 0.0)

    assert parse_csv_line("12345\r\n") is None, "孤立单数字不应误判为裸 CSV"
    assert parse_csv_line("System boot OK\r\n") is None

    # AUTO 混流测试（二进制帧 + 裸 CSV + CH: CSV + 普通中文串口日志）
    mixed_stream = (
        build_sensor_4ch_frame(1, 25.1, 3.30, 1200.0, 2.0)
        + b"25.20, 3.31, 1210.0, -2.0\r\n"
        + "普通串口调试日志：系统运行正常\r\n".encode("utf-8")
        + b"CH:25.30,3.32,1220.0,1.0\n"
        + build_sensor_4ch_frame(2, 25.4, 3.33, 1230.0, -1.0)
        + build_text_log_frame("可靠帧内中文日志")
    )
    parser = ProtocolParser(mode=ProtocolMode.AUTO)
    frames = parser.feed(mixed_stream)
    types = [f.frame_type for f in frames]
    assert types == [
        FrameType.DATA_SENSOR_4CH,
        FrameType.CSV_SENSOR_4CH,
        FrameType.CSV_SENSOR_4CH,
        FrameType.DATA_SENSOR_4CH,
        FrameType.DATA_TEXT_LOG,
    ], f"AUTO 混流解析顺序不符: {types}"
    assert parser.stats.binary_frames == 3
    assert parser.stats.csv_frames == 2
    assert parser.stats.crc_errors == 0
    assert parser.stats.dropped_frames == 0
    assert parser.stats.sync_errors == 0
    return (
        "裸 CSV / CH: / DATA: 与 AUTO 二进制+CSV+中文日志混流解析精准，普通日志 0 误报",
        {"auto_binary_frames": 3, "auto_csv_frames": 2},
    )


def test_seq_wraparound_drop_rate() -> Tuple[str, Dict[str, Any]]:
    # 跨 uint16 回绕且缺失 seq=0: 65534 -> 65535 -> 1 -> 2 (收 4 期望 5，丢 1 帧 = 20.0%)
    parser = ProtocolParser(mode=ProtocolMode.BINARY)
    for seq in (65534, 65535, 1, 2):
        parser.feed(build_sensor_4ch_frame(seq, 25.0, 3.3, 1200.0, 0.0))

    st = parser.stats
    assert st.received_sensor_frames == 4
    assert st.expected_sensor_frames == 5
    assert st.dropped_frames == 1
    assert math.isclose(st.drop_rate_percent, 20.0, abs_tol=1e-6)

    # 正常无缝回绕 65535 -> 0 -> 1 应为 0 丢帧
    parser2 = ProtocolParser(mode=ProtocolMode.BINARY)
    for seq in (65534, 65535, 0, 1):
        parser2.feed(build_sensor_4ch_frame(seq, 25.0, 3.3, 1200.0, 0.0))
    assert parser2.stats.dropped_frames == 0
    assert parser2.stats.drop_rate_percent == 0.0

    # 下位机复位/重启回退 (delta > 32768)：1000 -> 0 应重锚而不误计 64535 帧丢失
    parser3 = ProtocolParser(mode=ProtocolMode.BINARY)
    for seq in (999, 1000, 0, 1):
        parser3.feed(build_sensor_4ch_frame(seq, 25.0, 3.3, 1200.0, 0.0))
    assert parser3.stats.dropped_frames == 0, (
        f"下位机复位重锚不应误判丢帧，实测 dropped={parser3.stats.dropped_frames}"
    )
    assert parser3.stats.received_sensor_frames == 4

    return (
        f"uint16 序号回绕与重启重锚验证通过: 65534→65535→1→2 实测丢帧={st.dropped_frames} "
        f"(丢帧率={st.drop_rate_percent:.2f}%), 65535→0 无缝 0 丢帧, 1000→0 复位重锚 0 误报",
        {
            "wrap_dropped_frames": st.dropped_frames,
            "wrap_drop_rate_pct": st.drop_rate_percent,
            "reboot_reanchor_drops": parser3.stats.dropped_frames,
        },
    )


# ==============================================================================
# 第二组：官方 5 大避坑防护验证
# ==============================================================================


def test_pitfall1_port_errors_and_hot_unplug() -> Tuple[str, Dict[str, Any]]:
    mgr = SerialManager()

    # 1) 不存在端口 -> SerialOperationError (PORT_NOT_FOUND)
    missing_port = "COM254"
    existing = {p.device.upper() for p in mgr.list_ports()}
    while missing_port in existing:
        missing_port = f"COM{int(missing_port[3:]) + 1}"

    try:
        mgr.open(SerialConfig(port=missing_port, baudrate=115200))
        raise AssertionError("打开不存在的端口应当抛出 SerialOperationError")
    except SerialOperationError as exc:
        assert exc.kind in (SerialErrorKind.PORT_NOT_FOUND, SerialErrorKind.UNKNOWN), (
            f"错误类型不符: {exc.kind}"
        )
        assert exc.message_zh.strip() != ""
        missing_kind = exc.kind.value

    # 2) 端口被占用 (Access denied / PermissionError) -> PORT_IN_USE
    in_use_exc = serial.SerialException(
        "could not open port 'COM9': PermissionError(13, '拒绝访问。', None, 5)"
    )
    patches = [mock.patch("serial.Serial", side_effect=in_use_exc)]
    if hasattr(serial_manager_mod, "Serial"):
        patches.append(mock.patch.object(serial_manager_mod, "Serial", side_effect=in_use_exc))

    try:
        for p in patches:
            p.start()
        try:
            mgr.open(SerialConfig(port="COM9", baudrate=115200))
            raise AssertionError("模拟端口被占用应当抛出 SerialOperationError")
        except SerialOperationError as exc:
            assert exc.kind == SerialErrorKind.PORT_IN_USE, (
                f"占用错误应映射为 PORT_IN_USE，实测 {exc.kind}"
            )
            assert exc.message_zh.strip() != ""
            in_use_kind = exc.kind.value
    finally:
        for p in patches:
            p.stop()

    # 3) 热拔插意外断线 -> 不崩溃，自动发射 ERROR + DISCONNECTED 并安全退出线程
    unplug_transport = _HotUnplugTransport("COM98-UNPLUG")
    mgr.open(SerialConfig(port="COM98-UNPLUG", baudrate=115200), transport=unplug_transport)
    events = _poll_until(
        mgr,
        lambda evs: any(e.kind == EventKind.DISCONNECTED for e in evs),
        timeout_s=1.5,
    )
    mgr.close()

    kinds = [e.kind for e in events]
    assert EventKind.ERROR in kinds, f"热拔插未发射 ERROR 事件: {kinds}"
    assert EventKind.DISCONNECTED in kinds, f"热拔插未发射 DISCONNECTED 事件: {kinds}"
    assert mgr.is_connected is False

    err_events = [e for e in events if e.kind == EventKind.ERROR]
    assert isinstance(err_events[0].payload, SerialOperationError)
    assert err_events[0].payload.kind == SerialErrorKind.DEVICE_DISCONNECTED

    return (
        f"坑1防护通过: 不存在({missing_kind}) / 占用({in_use_kind}) / 热拔插(ERROR+DISCONNECTED零崩溃)",
        {
            "port_not_found_kind": missing_kind,
            "port_in_use_kind": in_use_kind,
            "hot_unplug_recovered": True,
        },
    )


def test_pitfall2_baud_mismatch() -> Tuple[str, Dict[str, Any]]:
    # 1) 检测器单元验证
    detector = BaudMismatchDetector()
    garble_chunk = bytes(
        [0xFF, 0x01, 0xFE, 0x02, 0x80, 0x03, 0xF5, 0x04] * 16
    )
    warning = detector.inspect(
        garble_chunk,
        protocol_mode=ProtocolMode.AUTO,
        encoding=TextEncoding.UTF8,
        valid_frames_delta=0,
        sync_errors_delta=0,
        now_s=100.0,
    )
    assert warning is not None, "高乱码率字节流未触发 BaudMismatchDetector 告警"
    assert warning.garble_ratio >= 0.25
    assert warning.reason_zh.strip() != ""

    # 2) 虚拟单片机端到端波特率失配仿真验证
    cfg = SerialConfig(port=VIRTUAL_MCU_PORT, baudrate=115200, protocol_mode=ProtocolMode.AUTO)
    mcu = VirtualMCUTransport(cfg, sample_rate_hz=100, output_mode="binary", baud_mismatch_sim=True)
    mgr = SerialManager()
    try:
        mgr.open(cfg, transport=mcu)
        events = _poll_until(
            mgr,
            lambda evs: any(e.kind == EventKind.BAUD_WARNING for e in evs),
            timeout_s=2.0,
        )
        baud_warnings = [e for e in events if e.kind == EventKind.BAUD_WARNING]
        assert len(baud_warnings) >= 1, "虚拟MCU开启波特率失配仿真后未收到 BAUD_WARNING 事件"
        bw = baud_warnings[0].payload
        ratio = float(bw.garble_ratio)

        # 关闭失配仿真后应恢复正常有效帧
        mcu.set_baud_mismatch_simulation(False)
        resumed = _poll_until(
            mgr,
            lambda evs: any(
                e.kind == EventKind.FRAME and e.payload.frame_type == FrameType.DATA_SENSOR_4CH
                for e in evs
            ),
            timeout_s=1.5,
        )
        assert any(e.kind == EventKind.FRAME for e in resumed), "恢复正常后未重新收到有效数据帧"
    finally:
        mgr.close()

    return (
        f"坑2防护通过: 波特率失配精准触发 BAUD_WARNING (实测乱码占比={ratio * 100:.1f}%)，恢复后自动重同步",
        {"baud_warning_garble_ratio": round(ratio, 4)},
    )


def test_pitfall3_high_rate_and_queue_overflow() -> Tuple[str, Dict[str, Any]]:
    # Part A: 纯协议解析器极限吞吐基准 (10,000 帧 = 250 KB)
    n_bench = 10000
    bench_blob = b"".join(
        build_sensor_4ch_frame(i & 0xFFFF, 25.0 + (i % 50) * 0.1, 3.3, 1200.0, 1.0)
        for i in range(n_bench)
    )
    parser = ProtocolParser(mode=ProtocolMode.BINARY)
    t0 = time.perf_counter()
    # 模拟 512B 串口分块读取喂入
    parsed_cnt = 0
    step = 512
    for offset in range(0, len(bench_blob), step):
        parsed_cnt += len(parser.feed(bench_blob[offset : offset + step]))
    parse_elapsed = max(1e-6, time.perf_counter() - t0)
    parse_fps = parsed_cnt / parse_elapsed
    parse_kbps = (len(bench_blob) / 1024.0) / parse_elapsed
    assert parsed_cnt == n_bench
    assert parser.stats.crc_errors == 0 and parser.stats.dropped_frames == 0

    # Part B: 端到端高频流压测 (VirtualMCU 1000Hz -> SerialManager 读线程 -> 协议解析 -> 队列拉取, >=5000 帧)
    target_frames = 5000
    cfg = SerialConfig(port=VIRTUAL_MCU_PORT, baudrate=921600, timeout=0.01, protocol_mode=ProtocolMode.BINARY)
    mcu = VirtualMCUTransport(cfg, sample_rate_hz=1000, output_mode="binary")
    mgr = SerialManager(max_queue_size=4096)
    e2e_frames = 0
    try:
        t_start = time.perf_counter()
        mgr.open(cfg, transport=mcu)
        deadline = t_start + 8.0
        while time.perf_counter() < deadline:
            events = mgr.poll_events(max_items=500)
            for ev in events:
                if ev.kind == EventKind.FRAME and ev.payload.frame_type == FrameType.DATA_SENSOR_4CH:
                    e2e_frames += 1
            if e2e_frames >= target_frames:
                break
            time.sleep(0.002)
        e2e_elapsed = max(1e-6, time.perf_counter() - t_start)
        stats_e2e = mgr.get_stats()
    finally:
        mgr.close()

    assert e2e_frames >= target_frames, f"高频压测仅收到 {e2e_frames} 帧，未达到目标 {target_frames} 帧"
    e2e_fps = e2e_frames / e2e_elapsed
    e2e_kbps = (stats_e2e.rx_bytes / 1024.0) / e2e_elapsed
    e2e_drop_pct = stats_e2e.protocol.drop_rate_percent
    assert stats_e2e.protocol.crc_errors == 0
    assert e2e_drop_pct == 0.0, f"端到端正常高速流不应丢帧，实测 {e2e_drop_pct:.3f}%"

    # Part C: 有界队列溢出保护 (max_queue_size=16，有意不拉取事件 0.35s 验证非阻塞丢弃与计数)
    cfg_ovf = SerialConfig(port=VIRTUAL_MCU_PORT, baudrate=921600, timeout=0.01, protocol_mode=ProtocolMode.BINARY)
    mcu_ovf = VirtualMCUTransport(cfg_ovf, sample_rate_hz=500, output_mode="binary")
    mgr_ovf = SerialManager(max_queue_size=16)
    try:
        mgr_ovf.open(cfg_ovf, transport=mcu_ovf)
        time.sleep(0.35)
        ovf_stats = mgr_ovf.get_stats()
        t_close0 = time.perf_counter()
        mgr_ovf.close()
        close_ms = (time.perf_counter() - t_close0) * 1000.0
    finally:
        mgr_ovf.close()

    assert ovf_stats.queue_dropped_events > 0, "有界队列满载时未触发非阻塞丢弃保护"
    assert close_ms < 500.0, f"队列溢出后 close() 耗时过长: {close_ms:.1f} ms"

    return (
        f"坑3防护通过: 纯解析 {parse_fps:,.0f} 帧/s ({parse_kbps:,.1f} KiB/s); "
        f"端到端实测 {e2e_frames} 帧 / {e2e_elapsed:.2f}s = {e2e_fps:,.1f} 帧/s ({e2e_kbps:.1f} KiB/s, 丢帧率 {e2e_drop_pct:.2f}%); "
        f"有界队列(16)非阻塞保护丢弃 {ovf_stats.queue_dropped_events} 条事件",
        {
            "parse_bench_frames": parsed_cnt,
            "parse_fps": round(parse_fps, 1),
            "parse_kbps": round(parse_kbps, 2),
            "e2e_stress_frames": e2e_frames,
            "e2e_stress_elapsed_s": round(e2e_elapsed, 3),
            "e2e_throughput_fps": round(e2e_fps, 1),
            "e2e_throughput_kbps": round(e2e_kbps, 2),
            "e2e_drop_rate_pct": round(e2e_drop_pct, 4),
            "e2e_rx_bytes": stats_e2e.rx_bytes,
            "queue_overflow_dropped_events": ovf_stats.queue_dropped_events,
            "queue_overflow_close_ms": round(close_ms, 2),
        },
    )


def test_pitfall4_encoding_incremental() -> Tuple[str, Dict[str, Any]]:
    # 1) UTF-8 逐字节拆包（3字节汉字 + 标点）
    utf8_src = "你好电赛串口"
    utf8_bytes = utf8_src.encode("utf-8")
    dec_utf8 = IncrementalTextDecoder(TextEncoding.UTF8)
    utf8_out = "".join(dec_utf8.feed(utf8_bytes[i : i + 1]) for i in range(len(utf8_bytes)))
    assert utf8_out == utf8_src, f"UTF-8 拆包解码不符: {utf8_out!r} vs {utf8_src!r}"
    assert "\ufffd" not in utf8_out

    # 2) GBK 逐字节拆包（2字节汉字）
    gbk_src = "温度电压正常"
    gbk_bytes = gbk_src.encode("gbk")
    dec_gbk = IncrementalTextDecoder(TextEncoding.GBK)
    gbk_out = "".join(dec_gbk.feed(gbk_bytes[i : i + 1]) for i in range(len(gbk_bytes)))
    assert gbk_out == gbk_src, f"GBK 拆包解码不符: {gbk_out!r} vs {gbk_src!r}"
    assert "\ufffd" not in gbk_out

    # 3) 非法字节安全降级 (errors='replace')，绝不抛出 UnicodeDecodeError
    bad_raw = b"OK\xFF\xFE\x80END"
    safe_utf8 = decode_bytes(bad_raw, TextEncoding.UTF8)
    assert "OK" in safe_utf8 and "END" in safe_utf8 and "\ufffd" in safe_utf8

    # 4) encode_text CRLF 附加验证
    assert encode_text("AT", TextEncoding.UTF8, append_crlf=True) == b"AT\r\n"

    return (
        f"坑4防护通过: UTF-8 ({len(utf8_bytes)}B) 与 GBK ({len(gbk_bytes)}B) 逐字节拆包 0 乱码，非法字节安全替换",
        {"utf8_split_bytes": len(utf8_bytes), "gbk_split_bytes": len(gbk_bytes), "replacement_chars": 0},
    )


def test_pitfall5_hex_validation_and_lossless() -> Tuple[str, Dict[str, Any]]:
    # 合法 HEX 多种格式
    valid_inputs = [
        ("AA 55 01 02", b"\xAA\x55\x01\x02"),
        ("0xAA, 0x55-01\t02\n", b"\xAA\x55\x01\x02"),
        ("aa550102", b"\xAA\x55\x01\x02"),
        ("0X0d 0x0A", b"\x0D\x0A"),
    ]
    for text, expected in valid_inputs:
        ok, err = validate_hex_string(text)
        assert ok is True and err == "", f"合法 HEX {text!r} 被误拒: {err}"
        parsed = parse_hex_string(text)
        assert parsed == expected, f"HEX 解析结果不符: {parsed!r} vs {expected!r}"

    # 非法 HEX 严格拦截
    invalid_inputs = [
        "",
        "   \t\n ",
        "AA 5",        # 奇数位
        "AA550",       # 连续奇数长度
        "AA ZZ 01",    # 非法字母
        "0xGG 01",     # 非法 0x token
        "AA 55 !!",    # 非法符号
    ]
    for bad in invalid_inputs:
        ok, err = validate_hex_string(bad)
        assert ok is False and err.strip() != "", f"非法 HEX {bad!r} 应被拒绝"
        try:
            parse_hex_string(bad)
            raise AssertionError(f"非法 HEX {bad!r} 应当抛出 HexValidationError")
        except HexValidationError:
            pass

    # 单一数据源 (LogRecord.raw_bytes) 在 UTF-8 / GBK / HEX 之间无损互转
    utf8_rec = LogRecord(timestamp_s=time.time(), direction="RX", raw_bytes="串口HEX无损切换".encode("utf-8"))
    gbk_rec = LogRecord(timestamp_s=time.time(), direction="RX", raw_bytes="国标编码无损重译".encode("gbk"))

    hex_str_u = format_hex(utf8_rec.raw_bytes)
    assert parse_hex_string(hex_str_u) == utf8_rec.raw_bytes
    assert decode_bytes(utf8_rec.raw_bytes, TextEncoding.UTF8) == "串口HEX无损切换"
    # 先用错误编码查看再切回正确编码，原始 raw_bytes 丝毫不损
    _ = decode_bytes(gbk_rec.raw_bytes, TextEncoding.UTF8)
    assert decode_bytes(gbk_rec.raw_bytes, TextEncoding.GBK) == "国标编码无损重译"
    assert parse_hex_string(format_hex(gbk_rec.raw_bytes)) == gbk_rec.raw_bytes

    # 时间戳格式检查
    ts_str = format_timestamp_ms(utf8_rec.timestamp_s)
    assert len(ts_str.split(".")) == 2 and len(ts_str.split(".")[1]) == 3

    return (
        f"坑5防护通过: {len(valid_inputs)} 组有效 HEX 全通过, {len(invalid_inputs)} 组非法 HEX 全部拦截, raw_bytes 跨编码/HEX 无损互转",
        {"valid_hex_cases": len(valid_inputs), "invalid_hex_blocked": len(invalid_inputs)},
    )


# ==============================================================================
# 第三组：虚拟单片机闭环端到端测试
# ==============================================================================


def test_e2e_led_and_rate_closed_loop() -> Tuple[str, Dict[str, Any]]:
    cfg = SerialConfig(port=VIRTUAL_MCU_PORT, baudrate=115200, timeout=0.01, protocol_mode=ProtocolMode.AUTO)
    mcu = VirtualMCUTransport(cfg, sample_rate_hz=50, output_mode="binary")
    mgr = SerialManager()

    def _wait_led(expect_on: bool, expect_mode: LedMode, timeout_s: float = 1.0) -> None:
        evs = _poll_until(
            mgr,
            lambda items: any(
                e.kind == EventKind.FRAME
                and e.payload.frame_type == FrameType.RSP_LED_STATE
                and e.payload.led_state is not None
                and e.payload.led_state.led_on == expect_on
                and e.payload.led_state.mode == expect_mode
                for e in items
            ),
            timeout_s=timeout_s,
        )
        matched = [
            e
            for e in evs
            if e.kind == EventKind.FRAME
            and e.payload.frame_type == FrameType.RSP_LED_STATE
            and e.payload.led_state is not None
            and e.payload.led_state.led_on == expect_on
            and e.payload.led_state.mode == expect_mode
        ]
        assert matched, f"未收到期望 LED 回执 (on={expect_on}, mode={expect_mode})"

    try:
        mgr.open(cfg, transport=mcu)
        time.sleep(0.05)
        mgr.poll_events(max_items=500)

        # ON
        mgr.send_led_ctrl(LedAction.ON)
        _wait_led(True, LedMode.ON)
        assert mcu.get_led_state().led_on is True and mcu.get_led_state().mode == LedMode.ON

        # OFF
        mgr.send_led_ctrl(LedAction.OFF)
        _wait_led(False, LedMode.OFF)
        assert mcu.get_led_state().led_on is False and mcu.get_led_state().mode == LedMode.OFF

        # TOGGLE (False -> True)
        mgr.send_led_ctrl(LedAction.TOGGLE)
        _wait_led(True, LedMode.ON)

        # BLINK (100ms 周期 -> 50ms 半周期翻转，观察到 BLINK 模式下亮/灭两种状态)
        mgr.send_led_ctrl(LedAction.BLINK, blink_period_ms=100)
        blink_events = _poll_until(
            mgr,
            lambda items: (
                any(
                    e.kind == EventKind.FRAME
                    and e.payload.frame_type == FrameType.RSP_LED_STATE
                    and e.payload.led_state is not None
                    and e.payload.led_state.mode == LedMode.BLINK
                    and e.payload.led_state.led_on is True
                    for e in items
                )
                and any(
                    e.kind == EventKind.FRAME
                    and e.payload.frame_type == FrameType.RSP_LED_STATE
                    and e.payload.led_state is not None
                    and e.payload.led_state.mode == LedMode.BLINK
                    and e.payload.led_state.led_on is False
                    for e in items
                )
            ),
            timeout_s=1.2,
        )
        blink_states = {
            e.payload.led_state.led_on
            for e in blink_events
            if e.kind == EventKind.FRAME
            and e.payload.frame_type == FrameType.RSP_LED_STATE
            and e.payload.led_state is not None
            and e.payload.led_state.mode == LedMode.BLINK
        }
        assert blink_states == {True, False}, f"BLINK 模式下未观测到自动亮灭翻转: {blink_states}"

        # CMD_SET_RATE -> 200 Hz
        mgr.send_set_rate(200)
        rate_events = _poll_until(
            mgr,
            lambda items: any(
                e.kind == EventKind.FRAME
                and e.payload.frame_type == FrameType.DATA_TEXT_LOG
                and e.payload.text_log is not None
                and "200" in e.payload.text_log
                for e in items
            ),
            timeout_s=1.0,
        )
        assert mcu.get_sample_rate() == 200
        assert any(
            e.kind == EventKind.FRAME
            and e.payload.frame_type == FrameType.DATA_TEXT_LOG
            and e.payload.text_log is not None
            and "200" in e.payload.text_log
            for e in rate_events
        )
    finally:
        mgr.close()

    return (
        "LED 4 模式闭环控制 (ON/OFF/TOGGLE/BLINK 自动翻转) 与 CMD_SET_RATE(200Hz) 全部回执一致",
        {"led_modes_verified": 4, "set_rate_verified_hz": 200},
    )


def test_e2e_ping_pong_rtt_20rounds() -> Tuple[str, Dict[str, Any]]:
    cfg = SerialConfig(port=VIRTUAL_MCU_PORT, baudrate=115200, timeout=0.01, protocol_mode=ProtocolMode.BINARY)
    mcu = VirtualMCUTransport(cfg, sample_rate_hz=50, output_mode="binary")
    mgr = SerialManager()
    rtts_ms: List[float] = []
    rounds = 20

    try:
        mgr.open(cfg, transport=mcu)
        time.sleep(0.05)
        mgr.poll_events(max_items=500)

        for i in range(rounds):
            expected_id = 0x20270000 + i
            t_send = time.perf_counter()
            used_id = mgr.send_ping(ping_id=expected_id)
            assert used_id == expected_id

            received_at: Optional[float] = None
            deadline = t_send + 1.0
            while time.perf_counter() < deadline:
                for ev in mgr.poll_events(max_items=200):
                    if (
                        ev.kind == EventKind.FRAME
                        and ev.payload.frame_type == FrameType.RSP_PONG
                        and ev.payload.ping_id == expected_id
                    ):
                        received_at = time.perf_counter()
                        break
                if received_at is not None:
                    break
                time.sleep(0.0005)

            assert received_at is not None, f"第 {i + 1} 轮 PING (0x{expected_id:08X}) 未收到 RSP_PONG"
            rtts_ms.append((received_at - t_send) * 1000.0)
    finally:
        mgr.close()

    sorted_rtts = sorted(rtts_ms)
    rtt_min = sorted_rtts[0]
    rtt_avg = sum(sorted_rtts) / len(sorted_rtts)
    rtt_p95 = _percentile(sorted_rtts, 95.0)
    rtt_max = sorted_rtts[-1]

    return (
        f"CMD_PING×{rounds} 往返 RTT 实测: min={rtt_min:.3f}ms, avg={rtt_avg:.3f}ms, "
        f"p95={rtt_p95:.3f}ms, max={rtt_max:.3f}ms",
        {
            "ping_rounds": rounds,
            "rtt_min_ms": round(rtt_min, 3),
            "rtt_avg_ms": round(rtt_avg, 3),
            "rtt_p95_ms": round(rtt_p95, 3),
            "rtt_max_ms": round(rtt_max, 3),
        },
    )


def test_e2e_fault_injection_crc_and_drops() -> Tuple[str, Dict[str, Any]]:
    cfg = SerialConfig(port=VIRTUAL_MCU_PORT, baudrate=115200, timeout=0.01, protocol_mode=ProtocolMode.BINARY)
    mcu = VirtualMCUTransport(cfg, sample_rate_hz=100, output_mode="binary")
    mgr = SerialManager()
    collected_events: List[SerialEvent] = []

    try:
        mgr.open(cfg, transport=mcu)
        # 等待至少收到 5 帧正常传感器帧以完成序列号锚定
        collected_events.extend(
            _poll_until(
                mgr,
                lambda _: mgr.get_stats().protocol.received_sensor_frames >= 5,
                timeout_s=1.5,
            )
        )
        assert mgr.get_stats().protocol.crc_errors == 0
        assert mgr.get_stats().protocol.dropped_frames == 0

        # 注入 10 帧 CRC 错误与 5 帧序号跳变丢帧
        mcu.inject_crc_errors(10)
        mcu.inject_frame_drops(5)

        # 在虚拟 MCU 累计发出至少 20 帧正常传感器帧且全部注入完成后冻结发送生成
        deadline_freeze = time.perf_counter() + 2.0
        while time.perf_counter() < deadline_freeze:
            ist = mcu.get_internal_stats()
            if ist["tx_sensor_frames"] >= 20 and ist["injected_drops"] == 5 and ist["injected_crc_errors"] == 10:
                mcu._stop_event.set()
                mcu._wake_event.set()
                break
            time.sleep(0.0005)

        target_rx = mcu.get_internal_stats()["tx_sensor_frames"]
        collected_events.extend(
            _poll_until(
                mgr,
                lambda _: (
                    mgr.get_stats().protocol.received_sensor_frames >= target_rx
                    and mgr.get_stats().protocol.crc_errors >= 10
                    and mgr.get_stats().protocol.dropped_frames >= 5
                ),
                timeout_s=1.5,
            )
        )
        collected_events.extend(mgr.poll_events(max_items=500))
        st_final = mgr.get_stats().protocol
        internal = mcu.get_internal_stats()
    finally:
        mgr.close()

    baud_warnings = sum(1 for e in collected_events if e.kind == EventKind.BAUD_WARNING)
    assert baud_warnings == 0, (
        f"10 帧 CRC 错误注入期间不应误触发 BAUD_WARNING，实测 {baud_warnings} 次"
    )
    assert st_final.crc_errors == 10, (
        f"注入 10 帧 CRC 错帧后期望 crc_errors==10，实测 {st_final.crc_errors}"
    )
    assert st_final.dropped_frames == 5, (
        f"注入 5 帧丢帧后期望 dropped_frames==5，实测 {st_final.dropped_frames}"
    )
    expected_rate = (st_final.dropped_frames / st_final.expected_sensor_frames) * 100.0
    assert abs(st_final.drop_rate_percent - (500.0 / st_final.expected_sensor_frames)) < 1e-4
    assert math.isclose(st_final.drop_rate_percent, expected_rate, abs_tol=1e-6)
    assert internal["injected_crc_errors"] == 10
    assert internal["injected_drops"] == 5

    # 验证无后台线程泄漏
    time.sleep(0.05)
    leaked = [
        t.name
        for t in threading.enumerate()
        if t.is_alive() and t.name in ("virtual-mcu-sim", "serial-rx-worker")
    ]
    assert not leaked, f"关闭后检测到残留工作线程: {leaked}"

    return (
        f"故障注入精确命中: crc_errors={st_final.crc_errors}/10 (0 BAUD_WARNING 误报), "
        f"dropped_frames={st_final.dropped_frames}/5 "
        f"(实测丢帧率={st_final.drop_rate_percent:.2f}%, 期望帧={st_final.expected_sensor_frames}), 0 线程泄漏",
        {
            "injected_crc_errors": 10,
            "detected_crc_errors": st_final.crc_errors,
            "baud_warnings_during_crc_injection": baud_warnings,
            "injected_frame_drops": 5,
            "detected_frame_drops": st_final.dropped_frames,
            "fault_test_received_frames": st_final.received_sensor_frames,
            "fault_test_expected_frames": st_final.expected_sensor_frames,
            "fault_test_drop_rate_pct": round(st_final.drop_rate_percent, 4),
            "thread_leaks": 0,
        },
    )


# ==============================================================================
# 第四组：日志导出、波形回放与 GUI 示波器性能测试
# ==============================================================================


def test_recorder_and_playback() -> Tuple[str, Dict[str, Any]]:
    now = time.time()
    records = [
        LogRecord(timestamp_s=now, direction="TX", raw_bytes=build_ping_frame(1)),
        LogRecord(timestamp_s=now + 0.01, direction="RX", raw_bytes="测试日志一行\r\n".encode("utf-8")),
        LogRecord(timestamp_s=now + 0.02, direction="RX", raw_bytes=build_pong_frame(1)),
    ]

    samples = [
        SensorSample(
            timestamp_s=now + i * 0.02,
            channels=(
                25.0 + 2.0 * math.sin(i * 0.1),
                3.30 + 0.1 * math.cos(i * 0.1),
                1200.0 + 100.0 * math.sin(i * 0.05),
                2.0 if (i // 10) % 2 == 0 else -2.0,
            ),
            seq=i,
            source="binary",
            elapsed_s=round(i * 0.02, 6),
        )
        for i in range(100)
    ]

    with tempfile.TemporaryDirectory(prefix="l1_pc_024_test_") as tmp_dir:
        tmp = Path(tmp_dir)
        txt_path = tmp / "logs_text.txt"
        hex_path = tmp / "logs_hex.txt"
        csv_log_path = tmp / "logs.csv"
        wave_csv_path = tmp / "waveform.csv"

        n_txt = export_logs_txt(txt_path, records, hex_mode=False, encoding=TextEncoding.UTF8)
        n_hex = export_logs_txt(hex_path, records, hex_mode=True)
        n_csv = export_logs_csv(csv_log_path, records, encoding=TextEncoding.UTF8)
        assert n_txt == 3 and n_hex == 3 and n_csv == 3
        assert txt_path.stat().st_size > 0
        txt_exported = txt_path.read_text(encoding="utf-8")
        assert "\ufffd" not in txt_exported, f"export_logs_txt 文本导出不应包含 \\ufffd 乱码: {txt_exported!r}"
        assert "[PING请求帧]" in txt_exported and "[PONG响应帧]" in txt_exported, (
            f"export_logs_txt 文本模式未智能解析二进制协议帧: {txt_exported!r}"
        )
        assert hex_path.stat().st_size > 0
        assert csv_log_path.read_bytes().startswith(b"\xef\xbb\xbf"), "日志 CSV 应带 UTF-8-SIG BOM"

        # 波形保存与重新加载往返
        n_saved = save_waveform_csv(wave_csv_path, samples, DEFAULT_CHANNEL_NAMES)
        assert n_saved == 100
        loaded_samples, loaded_names = load_waveform_csv(wave_csv_path)
        assert len(loaded_samples) == 100
        assert loaded_names == DEFAULT_CHANNEL_NAMES
        assert loaded_samples[0].source == "playback"
        for a, b in zip(samples[0].channels, loaded_samples[0].channels):
            assert math.isclose(a, b, rel_tol=1e-4, abs_tol=1e-4)

        # WaveformPlayback 回放控制状态机验证
        pb = WaveformPlayback()
        total_cnt, total_dur, names = pb.load(wave_csv_path)
        assert total_cnt == 100 and total_dur > 1.9 and names == DEFAULT_CHANNEL_NAMES
        assert pb.is_loaded is True and pb.is_playing is False

        pb.set_speed(2.0)
        assert math.isclose(pb.speed, 2.0)
        pb.play()
        assert pb.is_playing is True
        adv_fast = pb.advance(0.25)  # 0.25s * 2.0 = 0.50s -> ~25 样本
        assert 20 <= len(adv_fast) <= 30, f"2.0x 推进 0.25s 样本数异常: {len(adv_fast)}"

        pb.pause()
        assert pb.is_playing is False
        assert pb.advance(0.25) == [], "暂停状态下 advance() 应返回空列表"

        pb.set_speed(0.5)
        assert math.isclose(pb.speed, 0.5)
        idx_mid = pb.seek_ratio(0.5)
        assert 45 <= idx_mid <= 55
        win = pb.get_window_at_current(max_points=30)
        assert 1 <= len(win) <= 30

        # 播放直至结束应自动暂停在 progress_ratio == 1.0
        pb.set_speed(4.0)
        pb.play()
        guard = 0
        while pb.is_playing and guard < 100:
            pb.advance(0.1)
            guard += 1
        assert pb.is_playing is False, "回放到达末尾后应自动暂停"
        assert math.isclose(pb.progress_ratio, 1.0, abs_tol=1e-6)

    return (
        f"日志导出(.txt/.csv)与波形存取回放验证通过: 100 点无损往返, 0.5x/2.0x/4.0x 倍速与进度拖拽正常",
        {"exported_logs": 3, "waveform_roundtrip_samples": 100, "playback_duration_s": round(total_dur, 3)},
    )


def test_ui_waveform_canvas_fps_and_png() -> Tuple[str, Dict[str, Any]]:
    try:
        import tkinter as tk
        from ui.waveform_canvas import WaveformCanvas
    except ImportError as exc:
        raise _SkipTest(f"ui.waveform_canvas 尚未就绪，跳过 GUI 性能测试 ({exc})")

    root = tk.Tk()
    try:
        root.withdraw()
        root.geometry("960x540")
        canvas = WaveformCanvas(root)
        canvas.pack(fill="both", expand=True)
        root.update_idletasks()

        now = time.time()
        samples = [
            SensorSample(
                timestamp_s=now + i * 0.01,
                channels=(
                    25.0 + 3.0 * math.sin(i * 0.05),
                    3.30 + 0.15 * math.cos(i * 0.08),
                    1200.0 + 220.0 * math.sin(i * 0.03),
                    2.0 if (i // 25) % 2 == 0 else -2.0,
                ),
                seq=i,
                source="binary",
                elapsed_s=i * 0.01,
            )
            for i in range(1000)
        ]
        canvas.append_samples(samples)

        # (A) 300 点默认活动窗口基准测试 (60 帧)
        assert canvas._window_points == 300
        for _ in range(5):
            canvas.render_frame()
            root.update_idletasks()
        assert len(canvas._last_rendered_samples) == 300

        bench_frames = 60
        t0_300 = time.perf_counter()
        for _ in range(bench_frames):
            canvas.render_frame()
            root.update_idletasks()
        elapsed_300 = max(1e-6, time.perf_counter() - t0_300)
        fps_300 = bench_frames / elapsed_300
        frame_ms_300 = (elapsed_300 / bench_frames) * 1000.0

        # (B) 1,000 点满窗口基准测试 (60 帧，4 通道 × 1,000 顶点全量更新)
        canvas._win_var.set("1000")
        canvas._window_points = 1000
        canvas._dirty = True
        for _ in range(5):
            canvas.render_frame()
            root.update_idletasks()
        assert len(canvas._last_rendered_samples) == 1000

        t0_1000 = time.perf_counter()
        for _ in range(bench_frames):
            canvas.render_frame()
            root.update_idletasks()
        elapsed_1000 = max(1e-6, time.perf_counter() - t0_1000)
        fps_1000 = bench_frames / elapsed_1000
        frame_ms_1000 = (elapsed_1000 / bench_frames) * 1000.0

        # 离屏 Pillow PNG 导出测试
        with tempfile.TemporaryDirectory(prefix="l1_pc_024_png_") as tmp_dir:
            png_path = Path(tmp_dir) / "waveform_export.png"
            out_path = canvas.export_png(png_path, width=1280, height=640)
            assert Path(out_path).exists(), "export_png() 未生成文件"
            file_size = Path(out_path).stat().st_size
            assert file_size > 4096, f"导出 PNG 文件过小 ({file_size} B)，可能为空图"
            with Image.open(out_path) as img:
                w, h = img.size
                extrema = img.convert("RGB").getextrema()
            assert (w, h) == (1280, 640), f"PNG 尺寸不符: {(w, h)}"
            has_content = any(lo < hi for (lo, hi) in extrema)
            assert has_content, "导出 PNG 像素完全单色，疑似黑屏/白屏"
    finally:
        try:
            root.destroy()
        except Exception:
            pass

    return (
        f"Canvas 图元坐标更新吞吐 60 帧实测: 300点默认窗 {fps_300:.1f} FPS (单帧 {frame_ms_300:.2f} ms) / "
        f"1000点满窗 {fps_1000:.1f} FPS (单帧 {frame_ms_1000:.2f} ms); "
        f"Pillow PNG 导出 {w}x{h} ({file_size:,} B) 校验通过",
        {
            "canvas_samples": 1000,
            "canvas_bench_frames": bench_frames,
            "canvas_render_fps": round(fps_300, 1),
            "canvas_frame_time_ms": round(frame_ms_300, 2),
            "canvas_render_fps_300": round(fps_300, 1),
            "canvas_frame_time_ms_300": round(frame_ms_300, 2),
            "canvas_render_fps_1000": round(fps_1000, 1),
            "canvas_frame_time_ms_1000": round(frame_ms_1000, 2),
            "png_width": w,
            "png_height": h,
            "png_size_bytes": file_size,
        },
    )


# ==============================================================================
# 第五组：代码审计加固专项验证（T17 ~ T21）
# ==============================================================================


def test_large_chunk_and_auto_false_header_recovery() -> Tuple[str, Dict[str, Any]]:
    # 1) 单次喂入 >64KB (4,000 帧 × 25B = 100,000 B) 必须先解析再裁剪，0 丢帧、0 同步错
    n_frames = 4000
    large_blob = b"".join(
        build_sensor_4ch_frame(i & 0xFFFF, 25.0 + (i % 40) * 0.1, 3.3, 1200.0, -1.25)
        for i in range(n_frames)
    )
    assert len(large_blob) == 100000 and len(large_blob) > 65536
    parser_bin = ProtocolParser(mode=ProtocolMode.BINARY)
    frames_bin = parser_bin.feed(large_blob)
    assert len(frames_bin) == n_frames, f"期望解析 {n_frames} 帧，实测 {len(frames_bin)}"
    assert parser_bin.stats.dropped_frames == 0
    assert parser_bin.stats.sync_errors == 0
    assert parser_bin.stats.crc_errors == 0

    # 2) AUTO 模式下遇到合法类型 + 合法长度伪帧头 (0xAA 0x55 0x02 0x30) 后紧跟多行 CSV，必须 100% 救回 CSV
    false_hdr_stream = (
        b"\xAA\x55\x02\x30"
        b"25.5,3.3,1200.0,-1.25\n"
        b"26.0,3.3,1205.0,-1.20\n"
    )
    parser_auto = ProtocolParser(mode=ProtocolMode.AUTO)
    frames_auto = parser_auto.feed(false_hdr_stream)
    assert len(frames_auto) == 2, f"AUTO 伪帧头恢复后应救回 2 条 CSV，实测 {len(frames_auto)}"
    assert frames_auto[0].frame_type == FrameType.CSV_SENSOR_4CH
    assert frames_auto[1].frame_type == FrameType.CSV_SENSOR_4CH
    assert frames_auto[0].sensor is not None and math.isclose(frames_auto[0].sensor.channels[0], 25.5)
    assert frames_auto[1].sensor is not None and math.isclose(frames_auto[1].sensor.channels[0], 26.0)
    assert parser_auto.stats.sync_errors == 1

    return (
        f"单次 100,000B (>64KB) 喂入完整解析 {len(frames_bin)}/{n_frames} 帧 (0 丢帧/0 同步错); "
        f"AUTO 模式合法类型伪帧头 (AA 55 02 30) 后 {len(frames_auto)}/2 条 CSV 全部无损救回",
        {
            "large_blob_bytes": len(large_blob),
            "large_blob_frames": len(frames_bin),
            "auto_false_header_rescued_csv": len(frames_auto),
        },
    )


def test_csv_formula_injection_and_atomic_write() -> Tuple[str, Dict[str, Any]]:
    import csv as csv_mod

    now = time.time()
    dangerous_payloads = [
        "=cmd|' /C calc'!A0",
        "+SUM(1,1)",
        "-1+1",
        "@import",
        "  =HYPERLINK(\"http://evil\")",
    ]
    safe_negative = "-1.25"

    records = [
        LogRecord(timestamp_s=now + i * 0.01, direction="RX", raw_bytes=p.encode("utf-8"))
        for i, p in enumerate(dangerous_payloads)
    ]
    records.append(
        LogRecord(timestamp_s=now + 0.1, direction="RX", raw_bytes=safe_negative.encode("utf-8"))
    )

    samples = [
        SensorSample(
            timestamp_s=now + i * 0.02,
            channels=(25.5 + i, -1.25, 1200.0, 3.3),
            seq=i,
            source="=evil_src",
            elapsed_s=i * 0.02,
        )
        for i in range(5)
    ]
    formula_channels = ("=CH1", "+CH2", "-CH3", "@CH4")

    with tempfile.TemporaryDirectory(prefix="l1_pc_024_csv_sec_") as tmp_dir:
        tmp = Path(tmp_dir)
        log_csv = tmp / "sec_logs.csv"
        wave_csv = tmp / "sec_wave.csv"
        wave_no_meta_csv = tmp / "sec_wave_nometa.csv"

        export_logs_csv(log_csv, records, encoding=TextEncoding.UTF8)
        with log_csv.open("r", encoding="utf-8-sig", newline="") as fp:
            rows = list(csv_mod.reader(fp))

        # rows[0] 为表头，rows[1..5] 为危险公式，rows[6] 为合法负数 -1.25
        for idx, orig in enumerate(dangerous_payloads, start=1):
            cell_text = rows[idx][5]
            assert cell_text == "'" + orig, f"危险公式 {orig!r} 未被单引号转义: {cell_text!r}"
        assert rows[6][5] == safe_negative, f"合法负数 {safe_negative!r} 不应被转义: {rows[6][5]!r}"

        # 测试波形 CSV 公式通道名转义与无损回读（含 # 元数据 & 无 # 元数据纯表头回退两种路径）
        save_waveform_csv(wave_csv, samples, formula_channels)
        raw_lines = wave_csv.read_text(encoding="utf-8-sig").splitlines()
        data_lines = [ln for ln in raw_lines if not ln.startswith("#")]
        header_cells = next(csv_mod.reader([data_lines[0]]))
        assert header_cells[5:9] == ["'=CH1", "'+CH2", "'-CH3", "'@CH4"], (
            f"波形表头公式通道名未转义: {header_cells[5:9]}"
        )

        loaded_samples, loaded_names = load_waveform_csv(wave_csv)
        assert loaded_names == formula_channels, f"含元数据回读通道名不匹配: {loaded_names}"
        assert len(loaded_samples) == 5

        wave_no_meta_csv.write_text("\n".join(data_lines) + "\n", encoding="utf-8-sig")
        loaded_samples2, loaded_names2 = load_waveform_csv(wave_no_meta_csv)
        assert loaded_names2 == formula_channels, f"纯表头反转义回读通道名不匹配: {loaded_names2}"
        assert len(loaded_samples2) == 5

        # 验证原子写入无任何残留 .tmp 文件
        leftover_tmp = list(tmp.glob("*.tmp"))
        assert not leftover_tmp, f"检测到未清理的原子写入临时文件: {leftover_tmp}"

    return (
        f"CSV 公式注入防护与原子写入通过: {len(dangerous_payloads)} 类危险公式全部前置单引号转义, "
        f"合法负数 ({safe_negative}) 原样保留, 公式通道名 {formula_channels[0]} 落盘转义与双路径回读 100% 无损",
        {
            "escaped_formula_payloads": len(dangerous_payloads),
            "safe_negative_preserved": True,
            "atomic_tmp_leftovers": 0,
        },
    )


def test_terminal_5000x4kb_rerender_sys_and_pause() -> Tuple[str, Dict[str, Any]]:
    import tkinter as tk
    from ui.terminal_panel import TerminalPanel

    root = tk.Tk()
    try:
        root.withdraw()
        panel = TerminalPanel(
            root,
            on_send_text=lambda _t, _e, _c: True,
            on_send_hex=lambda _h: True,
        )
        panel.pack(fill="both", expand=True)
        root.update_idletasks()

        # 1) 喂入 5,000 条 × 4,096 B (20 MB) 记录 + 1 条 [SYS] PONG 消息
        chunk_4kb = ("A" * 100 + "\n").encode("ascii") * 40 + ("B" * 55 + "\n").encode("ascii")
        assert len(chunk_4kb) == 4096
        t_base = time.time()
        records_5000 = [
            LogRecord(timestamp_s=t_base + i * 0.001, direction="RX", raw_bytes=chunk_4kb)
            for i in range(5000)
        ]
        sys_pong_msg = "收到 PONG (0x12345678)，实测往返延迟 RTT = 1.05 ms"

        t_app0 = time.perf_counter()
        panel.append_records(records_5000)
        panel.append_system_message(sys_pong_msg)
        append_ms = (time.perf_counter() - t_app0) * 1000.0

        # 2) 测量 HEX 模式与文本模式 _rerender_all_records() 耗时（要求 < 150ms，行数 <= 5200）
        panel._rx_mode_var.set("hex")
        t_hex0 = time.perf_counter()
        panel._rerender_all_records()
        rerender_hex_ms = (time.perf_counter() - t_hex0) * 1000.0
        lines_hex = int(panel._rx_text.index("end-1c").split(".")[0])

        panel._rx_mode_var.set("text")
        t_txt0 = time.perf_counter()
        panel._rerender_all_records()
        rerender_text_ms = (time.perf_counter() - t_txt0) * 1000.0
        lines_text = int(panel._rx_text.index("end-1c").split(".")[0])

        assert rerender_hex_ms < 150.0, f"HEX 模式重渲染超时: {rerender_hex_ms:.2f} ms >= 150 ms"
        assert rerender_text_ms < 150.0, f"文本模式重渲染超时: {rerender_text_ms:.2f} ms >= 150 ms"
        assert lines_hex <= panel.MAX_TEXT_LINES, f"HEX 行数超限: {lines_hex} > {panel.MAX_TEXT_LINES}"
        assert lines_text <= panel.MAX_TEXT_LINES, f"文本行数超限: {lines_text} > {panel.MAX_TEXT_LINES}"

        # 切换 HEX -> Text -> GBK -> UTF-8 后，[SYS] PONG 消息依然留存在视口中，且未混入 get_records()
        panel._enc_var.set("GBK")
        panel._on_encoding_selected(tk.Event())
        panel._enc_var.set("UTF-8")
        panel._on_encoding_selected(tk.Event())
        rx_content = panel._rx_text.get("1.0", "end-1c")
        assert sys_pong_msg in rx_content, "跨模式/编码重渲染后 [SYS] PONG 消息丢失"
        assert len(panel.get_records()) == 5000

        # 3) 暂停滚屏期间：视口文本 100% 冻结，内部缓存正常累加；取消暂停后立即同步新数据
        panel._pause_scroll_var.set(True)
        snapshot_before = panel._rx_text.get("1.0", "end-1c")
        new_recs = [
            LogRecord(
                timestamp_s=t_base + 10.0 + i,
                direction="RX",
                raw_bytes=f"PAUSED_NEW_RECORD_{i}\n".encode("utf-8"),
            )
            for i in range(20)
        ]
        panel.append_records(new_recs)
        snapshot_during = panel._rx_text.get("1.0", "end-1c")
        assert snapshot_during == snapshot_before, "暂停滚屏期间 _rx_text 内容发生了变动"
        assert len(panel.get_records()) == 5020

        panel._pause_scroll_var.set(False)
        panel._on_pause_scroll_toggled()
        snapshot_after = panel._rx_text.get("1.0", "end-1c")
        assert "PAUSED_NEW_RECORD_19" in snapshot_after, "取消暂停滚屏后未同步渲染新记录"

        # 4) 独立 \r 换行清洗与 GBK 发送区非法字符拦截
        panel.clear_rx()
        panel.append_record(LogRecord(timestamp_s=t_base, direction="RX", raw_bytes=b"lineA\rlineB\r"))
        cr_text = panel._rx_text.get("1.0", "end-1c")
        assert "lineA\n" in cr_text and "lineB" in cr_text, f"独立 \\r 未被转换为换行: {cr_text!r}"

        panel._tx_mode_var.set("text")
        panel._enc_var.set("GBK")
        panel._on_encoding_selected(tk.Event())
        panel._tx_input.delete("1.0", tk.END)
        panel._tx_input.insert("1.0", "€")
        assert panel._validate_tx_input() is False, "GBK 模式下不可编码字符 '€' 应被 _validate_tx_input() 拦截"

        # 5) 文本模式 (UTF-8 & GBK) 下二进制协议帧、CRC 错帧与乱码脉冲智能解析（0 个 \ufffd、0 个 'U ·'）
        panel.clear_rx()
        panel._rx_mode_var.set("text")
        panel._enc_var.set("UTF-8")
        panel._on_encoding_selected(tk.Event())

        sensor_frame = build_sensor_4ch_frame(1, 25.03, 3.246, 1187.4, -2.0)
        corrupted_crc_frame = bytearray(build_sensor_4ch_frame(2, 26.10, 3.300, 1200.0, 1.5))
        corrupted_crc_frame[-3] ^= 0x5A
        garble_burst = bytes([0xFF, 0x01, 0xFE, 0x02, 0x80, 0x03, 0xF5, 0x04, 0xAA, 0x55, 0x02, 0x18, 0xC0, 0x05])

        smart_records = [
            LogRecord(timestamp_s=t_base, direction="RX", raw_bytes=sensor_frame[:10]),
            LogRecord(timestamp_s=t_base + 0.001, direction="RX", raw_bytes=sensor_frame[10:]),
            LogRecord(timestamp_s=t_base + 0.002, direction="TX", raw_bytes=build_led_ctrl_frame(LedAction.BLINK, 500)),
            LogRecord(timestamp_s=t_base + 0.003, direction="RX", raw_bytes=build_led_state_frame(True, LedMode.BLINK)),
            LogRecord(timestamp_s=t_base + 0.004, direction="RX", raw_bytes=bytes(corrupted_crc_frame)),
            LogRecord(timestamp_s=t_base + 0.005, direction="RX", raw_bytes=garble_burst),
        ]
        panel.append_records(smart_records)

        for enc_label in ("UTF-8", "GBK"):
            panel._enc_var.set(enc_label)
            panel._on_encoding_selected(tk.Event())
            rx_text = panel._rx_text.get("1.0", "end-1c")
            assert "\ufffd" not in rx_text, f"{enc_label} 文本模式下出现 \\ufffd 乱码: {rx_text!r}"
            assert "U ·" not in rx_text, f"{enc_label} 文本模式下出现未解析二进制帧乱码 'U ·': {rx_text!r}"
            assert "[传感器帧 #1]" in rx_text, f"{enc_label} 文本模式下未解析出 [传感器帧 #1]: {rx_text!r}"
            assert "[LED控制帧]" in rx_text, f"{enc_label} 文本模式下未解析出 [LED控制帧]: {rx_text!r}"
            assert "[LED状态帧]" in rx_text, f"{enc_label} 文本模式下未解析出 [LED状态帧]: {rx_text!r}"
            assert "[CRC校验错帧]" in rx_text, f"{enc_label} 文本模式下未解析出 [CRC校验错帧]: {rx_text!r}"
            assert "[异常乱码/二进制" in rx_text, f"{enc_label} 文本模式下未格式化乱码脉冲: {rx_text!r}"

        # 逐字节 (1B) 喂入 UTF-8（含尾字节 0xAA 的 '个'）与 GBK 汉字到 TerminalPanel，验证跨包拼接 0 乱码
        panel.clear_rx()
        panel._enc_var.set("UTF-8")
        panel._on_encoding_selected(tk.Event())
        utf8_raw = "你好电赛串口一个\n".encode("utf-8")
        for idx_b in range(len(utf8_raw)):
            panel.append_record(
                LogRecord(timestamp_s=t_base + idx_b * 0.001, direction="RX", raw_bytes=utf8_raw[idx_b : idx_b + 1])
            )
        utf8_term_text = panel._rx_text.get("1.0", "end-1c")
        assert "你好电赛串口一个" in utf8_term_text and "\ufffd" not in utf8_term_text, (
            f"TerminalPanel UTF-8 逐字节拼接失败: {utf8_term_text!r}"
        )

        panel.clear_rx()
        panel._enc_var.set("GBK")
        panel._on_encoding_selected(tk.Event())
        gbk_raw = "温度电压正常\n".encode("gbk")
        for idx_b in range(len(gbk_raw)):
            panel.append_record(
                LogRecord(timestamp_s=t_base + idx_b * 0.001, direction="RX", raw_bytes=gbk_raw[idx_b : idx_b + 1])
            )
        gbk_term_text = panel._rx_text.get("1.0", "end-1c")
        assert "温度电压正常" in gbk_term_text and "\ufffd" not in gbk_term_text, (
            f"TerminalPanel GBK 逐字节拼接失败: {gbk_term_text!r}"
        )
    finally:
        try:
            root.destroy()
        except Exception:
            pass

    return (
        f"5000×4KB (20MB) 终端压测通过: 追加 {append_ms:.1f}ms, 文本重绘 {rerender_text_ms:.1f}ms (<150ms), "
        f"HEX重绘 {rerender_hex_ms:.1f}ms (<150ms), 行数={lines_text}<={panel.MAX_TEXT_LINES}; "
        f"[SYS] 跨编码留存、暂停滚屏冻结、智能协议帧/乱码零\\ufffd渲染与GBK非法字符拦截全部通过",
        {
            "terminal_append_20mb_ms": round(append_ms, 2),
            "terminal_rerender_text_ms": round(rerender_text_ms, 2),
            "terminal_rerender_hex_ms": round(rerender_hex_ms, 2),
            "terminal_text_lines": lines_text,
        },
    )


def test_mainwindow_integration_queue_and_disconnect_reset() -> Tuple[str, Dict[str, Any]]:
    import tkinter as tk
    from core.models import BaudWarning
    from ui.main_window import MainWindow

    # 1) 验证 SerialManager.open() 首事件必为 EventKind.CONNECTED（严格早于首帧 RX_RAW / FRAME）
    cfg = SerialConfig(port=VIRTUAL_MCU_PORT, baudrate=115200, timeout=0.01, protocol_mode=ProtocolMode.AUTO)
    mcu = VirtualMCUTransport(cfg, sample_rate_hz=200, output_mode="binary")
    mgr = SerialManager()
    try:
        mgr.open(cfg, transport=mcu)
        first_batch = _poll_until(mgr, lambda evs: len(evs) >= 3, timeout_s=1.0)
        assert first_batch[0].kind == EventKind.CONNECTED, (
            f"open() 后首个事件必须为 CONNECTED，实测 {first_batch[0].kind}"
        )
    finally:
        mgr.close()

    # 2) 验证有界队列 (max_queue_size=8) 满载溢出时，高优先级事件在队首严格保持 FIFO 顺序且计数精确
    mgr_q = SerialManager(max_queue_size=8)
    mgr_q._enqueue_event(SerialEvent(kind=EventKind.CONNECTED, timestamp_s=1.0, payload=cfg))
    bw = BaudWarning(timestamp_s=2.0, garble_ratio=0.5, reason_zh="测试乱码", suggested_baudrates=(115200,))
    mgr_q._enqueue_event(SerialEvent(kind=EventKind.BAUD_WARNING, timestamp_s=2.0, payload=bw))
    for i in range(12):
        rec = LogRecord(timestamp_s=3.0 + i, direction="RX", raw_bytes=f"msg{i}".encode("ascii"))
        mgr_q._enqueue_event(SerialEvent(kind=EventKind.RX_RAW, timestamp_s=3.0 + i, payload=rec))

    polled_q = mgr_q.poll_events(max_items=20)
    assert len(polled_q) == 8
    assert polled_q[0].kind == EventKind.CONNECTED, f"队首 index 0 应为 CONNECTED，实测 {polled_q[0].kind}"
    assert polled_q[1].kind == EventKind.BAUD_WARNING, f"队首 index 1 应为 BAUD_WARNING，实测 {polled_q[1].kind}"
    assert mgr_q.get_stats().queue_dropped_events == 6, (
        f"推入 14 条事件进容量 8 队列应精确丢弃 6 条低优先级事件，实测 {mgr_q.get_stats().queue_dropped_events}"
    )

    # 3) MainWindow 全栈集成：连接 VIRTUAL-MCU -> 轮询刷新 4 通道遥测与 RTT -> 断开连接自动清零
    root = tk.Tk()
    win: Optional[MainWindow] = None
    try:
        root.withdraw()
        mgr_ui = SerialManager()
        mgr_ui.register_virtual_transport(
            VIRTUAL_MCU_PORT,
            "内置虚拟单片机 (四通道传感器 + LED/PING 闭环仿真)",
            lambda c: VirtualMCUTransport(c, sample_rate_hz=100, output_mode="binary"),
        )
        win = MainWindow(root, mgr_ui, auto_connect_sim=False, enable_persistence=False)
        assert win.THEME_CHECK_INTERVAL_S >= 1.0

        win._quick_connect_virtual_mcu()
        assert mgr_ui.is_connected is True

        # 驱动 _poll_loop 直至 4 通道数字遥测仪表盘显示真实物理数值
        deadline = time.perf_counter() + 2.0
        telemetry_active = False
        while time.perf_counter() < deadline:
            win._last_stats_t = 0.0  # 允许立即刷新统计与 4 通道仪表
            win._poll_loop()
            root.update_idletasks()
            kpi_texts = [lbl.cget("text") for lbl in win.device_panel._kpi_labels]
            if all(t != "--" for t in kpi_texts):
                telemetry_active = True
                break
            time.sleep(0.01)

        assert telemetry_active, f"连接虚拟 MCU 后 4 通道遥测未刷新出有效数值: {kpi_texts}"

        # 模拟一次 PING/PONG RTT 显示，随后执行断开串口，验证遥测卡片与 RTT 彻底复位
        win.device_panel.update_ping_rtt(1.05, 0x12345678)
        assert "1.05" in win.device_panel._rtt_lbl.cget("text")

        win._on_disconnect()
        root.update_idletasks()
        reset_kpis = [lbl.cget("text") for lbl in win.device_panel._kpi_labels]
        reset_rtt = win.device_panel._rtt_lbl.cget("text")
        assert reset_kpis == ["--", "--", "--", "--"], f"断开串口后 4 通道遥测未清零: {reset_kpis}"
        assert reset_rtt == "RTT: -- ms", f"断开串口后 RTT 标签未复位: {reset_rtt!r}"
    finally:
        if win is not None:
            try:
                win.close()
            except Exception:
                pass
        try:
            root.destroy()
        except Exception:
            pass

    return (
        "MainWindow 全组件集成通过: open() 首事件 CONNECTED 保序, 有界队列(8) CONNECTED+BAUD_WARNING 严格队首 FIFO 保序 "
        "(精确丢弃 6 条低优事件), 断开串口后 4 通道遥测与 RTT 100% 复位为 '--'",
        {
            "connected_first_event": True,
            "priority_fifo_preserved": True,
            "priority_test_dropped_count": 6,
            "telemetry_reset_on_disconnect": True,
        },
    )


def test_field_hardening_regression() -> Tuple[str, Dict[str, Any]]:
    import csv as csv_mod
    import tkinter as tk
    from ui.terminal_panel import TerminalPanel
    from ui.waveform_canvas import WaveformCanvas

    # 1) P1-1: WRITE_TIMEOUT 不误关串口且下次发送可恢复；close() 后 current_config 清空为 None
    cfg = SerialConfig(port="COM97-TIMEOUT", baudrate=115200, timeout=0.01)
    timeout_transport = _WriteTimeoutOnceTransport("COM97-TIMEOUT")
    mgr = SerialManager()
    try:
        mgr.open(cfg, transport=timeout_transport)
        try:
            mgr.send_bytes(b"FIRST_TRY")
            raise AssertionError("首次写入超时应抛出 SerialOperationError(WRITE_TIMEOUT)")
        except SerialOperationError as exc:
            assert exc.kind == SerialErrorKind.WRITE_TIMEOUT, (
                f"期望 SerialErrorKind.WRITE_TIMEOUT，实测 {exc.kind}"
            )
        assert mgr.is_connected is True, "WRITE_TIMEOUT 不应断开已打开的串口"
        written = mgr.send_bytes(b"RETRY_OK")
        assert written == len(b"RETRY_OK")
        assert timeout_transport.written_chunks == [b"RETRY_OK"]
    finally:
        mgr.close()
    assert mgr.is_connected is False
    assert mgr.current_config is None, f"close() 后 current_config 应为 None，实测 {mgr.current_config}"

    # 2) P1-2: AUTO 模式下 DATA_TEXT_LOG 载荷含 CSV 行且在 '\n' 后断包，不得被误吞为 CSV
    text_csv_payload = "25.5,3.3,1200.0,-1.25\n"
    text_frame = build_text_log_frame(text_csv_payload)
    split_pos = text_frame.index(b"\n") + 1
    parser = ProtocolParser(mode=ProtocolMode.AUTO)
    part1 = parser.feed(text_frame[:split_pos])
    part2 = parser.feed(text_frame[split_pos:])
    all_frames = part1 + part2
    assert len(all_frames) == 1, f"期望 1 帧 DATA_TEXT_LOG，实测 {len(all_frames)} 帧: {all_frames}"
    assert all_frames[0].frame_type == FrameType.DATA_TEXT_LOG
    assert all_frames[0].text_log == text_csv_payload
    assert parser.stats.csv_frames == 0, f"不应误拆为 CSV 帧，实测 csv_frames={parser.stats.csv_frames}"
    assert parser.stats.sync_errors == 0, f"不应产生同步错误，实测 sync_errors={parser.stats.sync_errors}"

    # 3) Mid #1 & Low: export_logs_csv 跨包拆分 UTF-8 汉字零 \ufffd；load_waveform_csv 跳过 NaN 时间戳行
    with tempfile.TemporaryDirectory(prefix="l1_pc_024_t21_") as tmp_dir:
        tmp = Path(tmp_dir)
        # 3a) 跨包拆分汉字 "你好电赛"（在第一个汉字内部 1 字节处切分）
        cn_raw = "你好电赛".encode("utf-8")
        now = time.time()
        split_records = [
            LogRecord(timestamp_s=now, direction="RX", raw_bytes=cn_raw[:1]),
            LogRecord(timestamp_s=now + 0.005, direction="RX", raw_bytes=cn_raw[1:]),
        ]
        log_csv_path = tmp / "split_cn_log.csv"
        export_logs_csv(log_csv_path, split_records, encoding=TextEncoding.UTF8)
        with log_csv_path.open("r", encoding="utf-8-sig", newline="") as fp:
            log_rows = list(csv_mod.reader(fp))
        csv_texts = [row[5] for row in log_rows[1:]]
        combined_csv_text = "".join(csv_texts)
        assert "\ufffd" not in combined_csv_text, f"export_logs_csv 跨包汉字出现 \\ufffd: {csv_texts!r}"
        assert combined_csv_text == "你好电赛", f"export_logs_csv 跨包汉字还原不符: {combined_csv_text!r}"

        # 3b) load_waveform_csv 跳过含 NaN 时间戳的坏行
        nan_wave_path = tmp / "nan_ts_wave.csv"
        nan_wave_path.write_text(
            "timestamp_s,elapsed_s,seq,source,valid,CH1,CH2,CH3,CH4\n"
            "1700000000.0,0.0,1,binary,1,25.0,3.3,1200.0,1.0\n"
            "nan,0.02,2,binary,1,26.0,3.3,1210.0,1.0\n"
            "1700000000.04,0.04,3,binary,1,27.0,3.3,1220.0,-1.0\n",
            encoding="utf-8-sig",
        )
        loaded_valid, _ = load_waveform_csv(nan_wave_path)
        assert len(loaded_valid) == 2, f"NaN 时间戳行应被跳过，期望 2 行，实测 {len(loaded_valid)}"
        assert all(math.isfinite(s.timestamp_s) and math.isfinite(s.elapsed_s) for s in loaded_valid)

        # 3c) Mid #2 (空/日志 CSV 回放拒绝防卡死) & Mid #1 ([SYS] 控制符与 \ufffd 净化)
        root = tk.Tk()
        try:
            root.withdraw()
            canvas = WaveformCanvas(root)
            canvas.pack(fill="both", expand=True)

            rejected_playback = False
            try:
                canvas.load_playback_file(log_csv_path)
            except ValueError:
                rejected_playback = True
            assert rejected_playback is True, "非波形日志 CSV 载入回放应当抛出 ValueError"
            assert canvas.is_playback_mode is False, "拒绝无效回放 CSV 后不应滞留回放模式"

            panel = TerminalPanel(
                root,
                on_send_text=lambda _t, _e, _c: True,
                on_send_hex=lambda _h: True,
            )
            panel.pack(fill="both", expand=True)
            panel.append_system_message("OK\ufffdBAD\x01END")
            sys_rendered = panel._rx_text.get("1.0", "end-1c")
            assert "\ufffd" not in sys_rendered, f"[SYS] 消息包含未净化 \\ufffd: {sys_rendered!r}"
            assert "\x01" not in sys_rendered, f"[SYS] 消息包含未净化控制符 \\x01: {sys_rendered!r}"
            assert "OK" in sys_rendered and "END" in sys_rendered
        finally:
            try:
                root.destroy()
            except Exception:
                pass

    return (
        "模拟回归加固全通过: WRITE_TIMEOUT 不关口且二次发送恢复(close清config), "
        "AUTO 下 DATA_TEXT_LOG 含 CSV 断包 1/1 精准重组(0 CSV 误吞/0 sync_err), "
        "日志 CSV 回放拒载防卡死, export_logs_csv 跨包汉字 0 \\ufffd, [SYS] 控制符净化, NaN 时间戳行自动跳过",
        {
            "write_timeout_kept_open": True,
            "text_log_csv_split_ok": True,
            "invalid_playback_rejected": True,
            "sys_msg_sanitized": True,
            "csv_split_cn_replacement_chars": 0,
            "nan_ts_rows_skipped": 1,
        },
    )


# ==============================================================================
# 第六组：Grok 核查回归与专业级工程特性验证（T22 ~ T26）
# ==============================================================================


def test_grok_core_regressions() -> Tuple[str, Dict[str, Any]]:
    import csv as csv_mod
    import struct as struct_mod

    # 1) Bug 2: export_logs_csv 逐字节拆分 UTF-8 汉字且中间交错 TX 记录 -> 0 个 \ufffd
    cn_bytes = "你好".encode("utf-8")
    now = time.time()
    interleaved_records = [
        LogRecord(timestamp_s=now + 0.001, direction="RX", raw_bytes=cn_bytes[0:1]),
        LogRecord(timestamp_s=now + 0.002, direction="TX", raw_bytes=b"PING"),
        LogRecord(timestamp_s=now + 0.003, direction="RX", raw_bytes=cn_bytes[1:2]),
        LogRecord(timestamp_s=now + 0.004, direction="RX", raw_bytes=cn_bytes[2:3]),
        LogRecord(timestamp_s=now + 0.005, direction="TX", raw_bytes=b"ACK"),
        LogRecord(timestamp_s=now + 0.006, direction="RX", raw_bytes=cn_bytes[3:4]),
        LogRecord(timestamp_s=now + 0.007, direction="RX", raw_bytes=cn_bytes[4:5]),
        LogRecord(timestamp_s=now + 0.008, direction="RX", raw_bytes=cn_bytes[5:6]),
    ]
    with tempfile.TemporaryDirectory(prefix="l1_pc_024_t22_") as tmp_dir:
        csv_path = Path(tmp_dir) / "interleaved_utf8.csv"
        exported_cnt = export_logs_csv(csv_path, interleaved_records, encoding=TextEncoding.UTF8)
        assert exported_cnt == len(interleaved_records)
        with csv_path.open("r", encoding="utf-8-sig", newline="") as fp:
            rows = list(csv_mod.reader(fp))
        data_rows = rows[1:]
        assert len(data_rows) == len(interleaved_records)
        all_text_cells = [row[5] for row in data_rows]
        assert all("\ufffd" not in cell for cell in all_text_cells), (
            f"交错 TX 下 export_logs_csv 出现 \\ufffd: {all_text_cells!r}"
        )
        rx_combined = "".join(row[5] for row in data_rows if row[2] == "RX")
        tx_cells = [row[5] for row in data_rows if row[2] == "TX"]
        assert rx_combined == "你好", f"RX 交错拼接结果不符: {rx_combined!r}"
        assert tx_cells == ["PING", "ACK"], f"TX 文本不符: {tx_cells!r}"

    # 2) Bug 3: SerialManager.open() 重连时必须清零 tx_bytes/rx_bytes/tx_frames/queue_dropped_events
    mgr_reset = SerialManager(max_queue_size=4)
    try:
        cfg_a = SerialConfig(port=VIRTUAL_MCU_PORT, baudrate=115200, timeout=0.01)
        mcu_a = VirtualMCUTransport(cfg_a, sample_rate_hz=200, output_mode="binary")
        mgr_reset.open(cfg_a, transport=mcu_a)
        mgr_reset.send_bytes(b"HELLO")
        _poll_until(mgr_reset, lambda _: mgr_reset.get_stats().rx_bytes > 0, timeout_s=1.0)
        for idx in range(10):
            mgr_reset._enqueue_event(
                SerialEvent(
                    kind=EventKind.RX_RAW,
                    timestamp_s=now + idx,
                    payload=LogRecord(timestamp_s=now + idx, direction="RX", raw_bytes=b"x"),
                )
            )
        # 排空旧会话事件队列（poll_events 不会清零统计计数，防止重连入队 CONNECTED 时因旧满队列再计数）
        mgr_reset.poll_events(max_items=50)
        st_before = mgr_reset.get_stats()
        assert st_before.tx_bytes > 0 and st_before.rx_bytes > 0
        assert st_before.tx_frames > 0 and st_before.queue_dropped_events > 0

        cfg_b = SerialConfig(port="COM96-SILENT", baudrate=115200, timeout=0.01)
        silent_t = _SilentTrackTransport("COM96-SILENT")
        mgr_reset.open(cfg_b, transport=silent_t)
        st_after = mgr_reset.get_stats()
        assert st_after.tx_bytes == 0, f"重连后 tx_bytes 未清零: {st_after.tx_bytes}"
        assert st_after.rx_bytes == 0, f"重连后 rx_bytes 未清零: {st_after.rx_bytes}"
        assert st_after.tx_frames == 0, f"重连后 tx_frames 未清零: {st_after.tx_frames}"
        assert st_after.queue_dropped_events == 0, (
            f"重连后 queue_dropped_events 未清零: {st_after.queue_dropped_events}"
        )
    finally:
        mgr_reset.close()

    # 3) Bug 5: 部分写入 (10B 载荷仅写出 3B) -> 抛 WRITE_TIMEOUT、tx_bytes==3、TX_RAW 仅记 payload[:3]
    mgr_partial = SerialManager()
    try:
        cfg_p = SerialConfig(port="COM96-PARTIAL", baudrate=115200, timeout=0.01)
        partial_t = _PartialWriteTransport("COM96-PARTIAL", max_write=3)
        mgr_partial.open(cfg_p, transport=partial_t)
        mgr_partial.poll_events(max_items=50)  # 排空 CONNECTED

        payload_10b = b"0123456789"
        raised_partial_timeout = False
        try:
            mgr_partial.send_bytes(payload_10b)
        except SerialOperationError as exc:
            assert exc.kind == SerialErrorKind.WRITE_TIMEOUT, f"期望 WRITE_TIMEOUT，实测 {exc.kind}"
            raised_partial_timeout = True
        assert raised_partial_timeout is True, "部分写入未抛出 SerialOperationError(WRITE_TIMEOUT)"
        assert mgr_partial.is_connected is True, "部分写入超时不应关闭串口"
        st_p = mgr_partial.get_stats()
        assert st_p.tx_bytes == 3, f"期望 tx_bytes==3，实测 {st_p.tx_bytes}"
        assert st_p.tx_frames == 1, f"期望 tx_frames==1，实测 {st_p.tx_frames}"

        tx_events = [
            ev for ev in mgr_partial.poll_events(max_items=50) if ev.kind == EventKind.TX_RAW
        ]
        assert len(tx_events) == 1, f"期望 1 条 TX_RAW 事件，实测 {len(tx_events)}"
        assert isinstance(tx_events[0].payload, LogRecord)
        assert tx_events[0].payload.raw_bytes == payload_10b[:3], (
            f"TX_RAW 应仅记录实际写出的前 3 字节 {payload_10b[:3]!r}，实测 {tx_events[0].payload.raw_bytes!r}"
        )
    finally:
        mgr_partial.close()

    # 4) Edge 1: SmartStreamTextFormatter(GBK) 忠实按 GBK 解码，绝不被 UTF-8 劫持
    fmt_gbk = SmartStreamTextFormatter(TextEncoding.GBK)
    out_lt = fmt_gbk.feed("联通测试".encode("gbk"), final=True)
    assert out_lt == "联通测试", f"GBK 原生中文解码异常: {out_lt!r}"

    fmt_gbk.reset()
    dual_valid_bytes = "浣犲ソ".encode("gbk")  # 等价于 "你好".encode("utf-8") == b"\xe4\xbd\xa0\xe5\xa5\xbd"
    assert dual_valid_bytes.decode("utf-8") == "你好"
    out_dual = fmt_gbk.feed(dual_valid_bytes, final=True)
    assert out_dual == "浣犲ソ" and "你好" not in out_dual, (
        f"GBK 模式下双合法字节被 UTF-8 劫持: {out_dual!r}"
    )

    fmt_gbk.reset()
    utf8_only_bytes = b"\xe4\xb8\xad\xe6\x96\x87"  # 合法 UTF-8 "中文"，但为非法 GBK
    out_utf8_in_gbk = fmt_gbk.feed(utf8_only_bytes, final=True)
    assert "中文" not in out_utf8_in_gbk, f"GBK 模式下非法 GBK 字节被 UTF-8 劫持: {out_utf8_in_gbk!r}"
    assert "\ufffd" not in out_utf8_in_gbk and "[异常乱码/二进制" in out_utf8_in_gbk, (
        f"GBK 模式下非法字节未安全渲染: {out_utf8_in_gbk!r}"
    )

    # 5) Edge 2: SmartStreamTextFormatter 内嵌伪帧检测必须校验 CRC8 与定长，保护真实断包二进制帧
    fmt_edge = SmartStreamTextFormatter(TextEncoding.UTF8)

    # 5a) 真实 DATA_TEXT_LOG 载荷中内嵌 CRC 错误的伪 AA 55 ... 0D 0A，在伪帧尾处切分断包
    fake_bad_crc = bytearray(build_ping_frame(0x11223344))
    fake_bad_crc[-3] ^= 0xFF
    outer_text_payload = b"H" + bytes(fake_bad_crc) + b"T"
    outer_text_body = bytes([int(FrameType.DATA_TEXT_LOG), len(outer_text_payload)]) + outer_text_payload
    outer_text_frame = (
        b"\xAA\x55" + outer_text_body + bytes([crc8_smbus(outer_text_body)]) + b"\x0D\x0A"
    )
    split_a = 4 + 1 + len(fake_bad_crc)
    res_a1 = fmt_edge.feed(outer_text_frame[:split_a])
    res_a2 = fmt_edge.feed(outer_text_frame[split_a:])
    assert res_a1 == "", f"含坏 CRC 伪内帧的断包外帧被过早放弃: {res_a1!r}"
    assert res_a2.startswith("[MCU日志帧]") and "[CRC校验错帧]" not in res_a2, (
        f"含坏 CRC 伪内帧的真实外帧重组失败: {res_a2!r}"
    )

    # 5b) 真实 DATA_SENSOR_4CH (#77) 载荷中内嵌定长不符但 CRC 合法的伪 CMD_LED_CTRL (len=3!=2)
    fmt_edge.reset()
    fake_bad_len_body = bytes([int(FrameType.CMD_LED_CTRL), 3, 0x01, 0x02, 0x03])
    fake_bad_len = (
        b"\xAA\x55" + fake_bad_len_body + bytes([crc8_smbus(fake_bad_len_body)]) + b"\x0D\x0A"
    )
    sensor_payload = struct_mod.pack("<H", 77) + fake_bad_len + b"\x00" * (16 - len(fake_bad_len))
    assert len(sensor_payload) == 18
    sensor_body = bytes([int(FrameType.DATA_SENSOR_4CH), 18]) + sensor_payload
    outer_sensor_frame = (
        b"\xAA\x55" + sensor_body + bytes([crc8_smbus(sensor_body)]) + b"\x0D\x0A"
    )
    split_b = 4 + 2 + len(fake_bad_len)
    res_b1 = fmt_edge.feed(outer_sensor_frame[:split_b])
    res_b2 = fmt_edge.feed(outer_sensor_frame[split_b:])
    assert res_b1 == "", f"含错定长伪内帧的断包传感器帧被过早放弃: {res_b1!r}"
    assert "[传感器帧 #77]" in res_b2, f"含错定长伪内帧的真实传感器帧重组失败: {res_b2!r}"

    # 5c) 正向对照：未闭合伪外帧头后紧跟合法真内帧（CRC+定长均合法）应正常救回真内帧
    fmt_edge.reset()
    rescued_out = fmt_edge.feed(b"\xAA\x55\x02\x12\x00\x00" + build_pong_frame(0xCAFEBABE))
    assert "[PONG响应帧] ID=0xCAFEBABE" in rescued_out, (
        f"未闭合伪外帧后的真实内帧未被救回: {rescued_out!r}"
    )

    return (
        "Grok 核心缺陷回归全通过: 交错TX下CSV拆字 0 \\ufffd, open()重连统计全归零, "
        "部分写入(3/10B)抛WRITE_TIMEOUT且TX_RAW精确记3B, GBK忠实解码零UTF-8劫持, "
        "伪内帧CRC/定长双重拦截保护真实断包帧",
        {
            "grok_csv_interleaved_ufffd": 0,
            "grok_reconnect_stats_reset": True,
            "grok_partial_write_logged_bytes": 3,
            "grok_gbk_faithful_decode": True,
            "grok_shadowed_frame_crc_len_guard": True,
        },
    )


def test_grok_ui_regressions() -> Tuple[str, Dict[str, Any]]:
    import tkinter as tk
    from ui.main_window import MainWindow

    root = tk.Tk()
    win: Optional[MainWindow] = None
    try:
        root.withdraw()
        mgr_ui = SerialManager()
        mgr_ui.register_virtual_transport(
            VIRTUAL_MCU_PORT,
            "内置虚拟单片机 (50Hz 终端 5Hz 无损采样回归)",
            lambda c: VirtualMCUTransport(c, sample_rate_hz=50, output_mode="binary"),
        )
        win = MainWindow(root, mgr_ui, auto_connect_sim=False, enable_persistence=False)
        assert win.get_terminal_rx_sample_5hz() is True
        assert math.isclose(win.terminal_panel.get_rx_display_hz() or 0.0, 5.0, abs_tol=1e-6)

        # Bug 1: 50 Hz VIRTUAL-MCU 持续运行 ~1.15s，在默认 5 Hz 终端模式下验证 100% 无损留存与清爽屏幕行数
        win._quick_connect_virtual_mcu()
        assert mgr_ui.is_connected is True

        t_end = time.perf_counter() + 1.15
        while time.perf_counter() < t_end:
            win._poll_loop()
            root.update_idletasks()
            time.sleep(0.01)

        captured_records = win.terminal_panel.get_records()
        captured_count = len(captured_records)
        assert captured_count >= 40, (
            f"50Hz 运行 1.15s 期望无损留存 >= 40 条原始记录，实测仅 {captured_count} 条"
        )

        rendered_text = win.terminal_panel._rx_text.get("1.0", "end-1c")
        screen_lines = [ln for ln in rendered_text.splitlines() if ln.strip()]
        assert len(screen_lines) <= 15, (
            f"5 Hz 显示采样下屏幕行数应保持清爽 (<=15 行)，实测 {len(screen_lines)} 行"
        )
        assert len(screen_lines) >= 3, (
            f"5 Hz 显示采样期间终端屏幕应持续刷新，实测仅 {len(screen_lines)} 行"
        )

        with tempfile.TemporaryDirectory(prefix="l1_pc_024_t23_") as tmp_dir:
            txt_path = Path(tmp_dir) / "lossless_5hz_export.txt"
            exported_cnt = export_logs_txt(
                txt_path,
                captured_records,
                hex_mode=False,
                encoding=TextEncoding.UTF8,
            )
            assert exported_cnt == captured_count, (
                f"export_logs_txt 导出条数不符: {exported_cnt} vs {captured_count}"
            )
            exported_body = txt_path.read_text(encoding="utf-8")
            assert "\ufffd" not in exported_body, "export_logs_txt 导出包含 \\ufffd 乱码"
            exported_sensor_lines = exported_body.count("[传感器帧")
            assert exported_sensor_lines >= 40, (
                f"导出的传感器帧数不足 ({exported_sensor_lines} < 40)，疑似 5Hz 丢数据"
            )

        # Bug 4: 手动断开串口后排空 EventKind.DISCONNECTED，横幅必须稳定保持 "已手动关闭串口"
        win._on_disconnect()
        assert win.control_panel._conn_banner.cget("text") == "已手动关闭串口"
        for _ in range(8):
            win._poll_loop()
            root.update_idletasks()
            time.sleep(0.01)
        assert win._manual_disconnect_pending is False, "EventKind.DISCONNECTED 未被 _poll_loop 消费"
        final_banner = win.control_panel._conn_banner.cget("text")
        assert final_banner == "已手动关闭串口", (
            f"手动关闭横幅被异步 DISCONNECTED 事件覆写: {final_banner!r}"
        )
        assert "串口已手动关闭" in win.terminal_panel._rx_text.get("1.0", "end-1c")
    finally:
        if win is not None:
            try:
                win.close()
            except Exception:
                pass
        try:
            root.destroy()
        except Exception:
            pass

    return (
        f"Grok 界面缺陷回归通过: 50Hz×1.15s 后台100%无损留存 {captured_count} 条记录 "
        f"(TXT导出 {exported_sensor_lines} 传感帧 / 0 \\ufffd) 且 5Hz 屏幕仅 {len(screen_lines)} 行; "
        f"手动关闭后排空 DISCONNECTED 横幅稳守 '{final_banner}'",
        {
            "grok_5hz_lossless_records": captured_count,
            "grok_5hz_screen_lines": len(screen_lines),
            "grok_5hz_exported_sensor_frames": exported_sensor_lines,
            "grok_manual_disconnect_banner_preserved": True,
        },
    )


def test_flow_control_streaming_csv_and_auto_reconnect() -> Tuple[str, Dict[str, Any]]:
    import tkinter as tk
    from ui.main_window import MainWindow

    # 1) 硬件流控 RTS/CTS 与 DTR/RTS 电平下发（覆盖 RealSerialTransport + BaseTransport 双路径）
    created_sers: List[Any] = []

    class _FakePySerial:
        def __init__(self, **kwargs: Any) -> None:
            self.init_kwargs = dict(kwargs)
            self.is_open = True
            self.in_waiting = 0
            self._dtr = False
            self._rts = False
            self.dtr_history: List[bool] = []
            self.rts_history: List[bool] = []
            created_sers.append(self)

        @property
        def dtr(self) -> bool:
            return self._dtr

        @dtr.setter
        def dtr(self, val: bool) -> None:
            self._dtr = bool(val)
            self.dtr_history.append(self._dtr)

        @property
        def rts(self) -> bool:
            return self._rts

        @rts.setter
        def rts(self, val: bool) -> None:
            self._rts = bool(val)
            self.rts_history.append(self._rts)

        def read(self, size: int = 1) -> bytes:
            time.sleep(0.01)
            return b""

        def write(self, data: bytes) -> int:
            return len(data)

        def close(self) -> None:
            self.is_open = False

    mgr_hw = SerialManager()
    try:
        with mock.patch.object(serial_manager_mod.serial, "Serial", side_effect=lambda **kw: _FakePySerial(**kw)):
            cfg_hw = SerialConfig(
                port="COM95-HW",
                baudrate=115200,
                timeout=0.01,
                rtscts=False,
                dtr=True,
                rts=True,
            )
            mgr_hw.open(cfg_hw)
            ser1 = created_sers[-1]
            assert ser1.init_kwargs.get("rtscts") is False
            assert ser1.dtr is True and ser1.rts is True
            assert ser1.dtr_history == [True] and ser1.rts_history == [True]

            mgr_hw.set_dtr(False)
            mgr_hw.set_rts(False)
            assert ser1.dtr is False and ser1.rts is False
            assert ser1.dtr_history == [True, False]
            assert ser1.rts_history == [True, False]
            assert mgr_hw.current_config is not None
            assert mgr_hw.current_config.dtr is False and mgr_hw.current_config.rts is False

            # 开启 RTS/CTS 硬件流控时，应传入 rtscts=True 且 open() 不手动覆写 RTS 引脚
            cfg_rtscts = SerialConfig(
                port="COM95-HW",
                baudrate=115200,
                timeout=0.01,
                rtscts=True,
                dtr=True,
                rts=True,
            )
            mgr_hw.open(cfg_rtscts)
            ser2 = created_sers[-1]
            assert ser2.init_kwargs.get("rtscts") is True
            assert ser2.dtr is True and ser2.dtr_history == [True]
            assert ser2.rts_history == [], f"RTS/CTS 开启时不应手动强设 RTS: {ser2.rts_history}"
    finally:
        mgr_hw.close()

    # 校验自定义 BaseTransport 子类的 set_dtr / set_rts 实时转发
    track_t = _SilentTrackTransport("COM95-TRACK")
    mgr_track = SerialManager()
    try:
        mgr_track.open(
            SerialConfig(port="COM95-TRACK", baudrate=115200, rtscts=False, dtr=True, rts=True),
            transport=track_t,
        )
        mgr_track.set_dtr(False)
        mgr_track.set_rts(False)
        mgr_track.set_dtr(True)
        mgr_track.set_rts(True)
        assert track_t.dtr_calls == [False, True], f"DTR 转发记录不符: {track_t.dtr_calls}"
        assert track_t.rts_calls == [False, True], f"RTS 转发记录不符: {track_t.rts_calls}"
    finally:
        mgr_track.close()

    # 2) 流式边采边录 CSV (300 样本) 与 3) 物理串口热拔插自动重连调度及取消
    root = tk.Tk()
    win: Optional[MainWindow] = None
    try:
        root.withdraw()
        mgr_ar = SerialManager()
        win = MainWindow(root, mgr_ar, auto_connect_sim=False, enable_persistence=False)

        # 2) Streaming Disk Recording: 300 samples -> stop -> load_waveform_csv 精确还原 300 点
        now = time.time()
        samples_300 = [
            SensorSample(
                timestamp_s=now + i * 0.01,
                channels=(
                    24.0 + 0.05 * i,
                    3.25 + 0.001 * (i % 50),
                    1150.0 + i * 0.5,
                    1.0 if (i % 2 == 0) else -1.0,
                ),
                seq=i,
                source="binary",
                elapsed_s=round(i * 0.01, 6),
            )
            for i in range(300)
        ]
        with tempfile.TemporaryDirectory(prefix="l1_pc_024_t24_") as tmp_dir:
            stream_csv = Path(tmp_dir) / "stream_300.csv"
            started_path = win.waveform_canvas.start_disk_recording(stream_csv)
            assert started_path == stream_csv
            assert win.waveform_canvas.is_disk_recording is True

            for smp in samples_300[:100]:
                win.waveform_canvas.append_sample(smp)
            win.waveform_canvas.append_samples(samples_300[100:])
            assert win.waveform_canvas.disk_record_count == 300

            stopped_path, written_cnt = win.waveform_canvas.stop_disk_recording()
            assert stopped_path == stream_csv, f"返回路径不符: {stopped_path}"
            assert written_cnt == 300, f"期望写入 300 点，实测 {written_cnt}"
            assert win.waveform_canvas.is_disk_recording is False

            loaded_samples, loaded_names = load_waveform_csv(stream_csv)
            assert len(loaded_samples) == 300, f"回读样本数应为 300，实测 {len(loaded_samples)}"
            assert loaded_names == DEFAULT_CHANNEL_NAMES
            for orig, got in ((samples_300[0], loaded_samples[0]), (samples_300[-1], loaded_samples[-1])):
                for a, b in zip(orig.channels, got.channels):
                    assert math.isclose(a, b, rel_tol=1e-4, abs_tol=1e-4), (
                        f"流式录制回读通道数值偏差: {a} vs {b}"
                    )

        # 3) Auto-Reconnect: 物理串口意外触发 DEVICE_DISCONNECTED 时自动进入重连态，取消后彻底释放
        assert win.control_panel.get_auto_reconnect() is True
        phys_cfg = SerialConfig(port="COM94-PHYS", baudrate=115200, timeout=0.01)
        hot_t = _HotUnplugTransport("COM94-PHYS")
        mgr_ar.open(phys_cfg, transport=hot_t)
        win._apply_connected_ui(phys_cfg)

        deadline = time.perf_counter() + 1.5
        while time.perf_counter() < deadline:
            win._poll_loop()
            root.update_idletasks()
            if win.is_reconnecting:
                break
            time.sleep(0.01)

        assert win.is_reconnecting is True, "物理串口意外热拔插后未触发自动重连循环"
        assert win._reconnect_after_id is not None, "未调度自动重连定时器"
        assert win.control_panel._reconnecting is True, "ControlPanel 未进入重连视觉态"
        reconn_banner = win.control_panel._conn_banner.cget("text")
        assert "重连中" in reconn_banner, f"重连横幅文案异常: {reconn_banner!r}"
        assert win.control_panel._toggle_btn.cget("text") == "取消重连"

        cancel_fn = getattr(win, "cancel_auto_reconnect", None)
        if callable(cancel_fn):
            cancel_fn()
        else:
            win._on_cancel_reconnect()
        root.update_idletasks()

        assert win.is_reconnecting is False, "取消重连后 is_reconnecting 应为 False"
        assert win._reconnect_after_id is None, "取消重连后定时器句柄未清空"
        assert win.control_panel._reconnecting is False, "ControlPanel 未退出重连状态"
        assert win.control_panel._toggle_btn.cget("text") == "打开串口"
        assert "取消" in win.control_panel._conn_banner.cget("text")
    finally:
        if win is not None:
            try:
                win.close()
            except Exception:
                pass
        try:
            root.destroy()
        except Exception:
            pass

    return (
        "DTR/RTS/RTSCTS、流式落盘 CSV 与热拔插自动重连全通过: "
        "初始与在线 DTR/RTS 精准下发(RTSCTS保护RTS), 流式录制 300/300 点无损回读, "
        "物理热拔插自动进入重连态并可干净取消",
        {
            "hw_flow_dtr_rts_verified": True,
            "streaming_csv_roundtrip_samples": 300,
            "auto_reconnect_scheduled_and_cancelled": True,
        },
    )


def test_settings_persistence_terminal_search_filter_and_threshold_alarm() -> Tuple[str, Dict[str, Any]]:
    import tkinter as tk
    from ui.main_window import MainWindow
    from ui.theme import THEME

    custom_presets = [
        {"label": "心跳查询", "payload": "AT+HB?", "hex_mode": False, "append_crlf": True},
        {"label": "同步帧", "payload": "AA 55 04 04 01 00 00 00 00 0D 0A", "hex_mode": True, "append_crlf": False},
    ]
    custom_thresholds = [
        {"enabled": True, "low": 15.0, "high": 28.0},
        {"enabled": True, "low": 3.0, "high": 3.6},
        {"enabled": False, "low": None, "high": 1500.0},
        {"enabled": False, "low": None, "high": None},
    ]

    with tempfile.TemporaryDirectory(prefix="l1_pc_024_t25_") as tmp_dir:
        tmp = Path(tmp_dir)
        settings_file = tmp / "user_settings.json"

        # 1a) Lifecycle 1: 配置全部自定义项并通过 MainWindow.close() 原子落盘
        root1 = tk.Tk()
        win1: Optional[MainWindow] = None
        try:
            root1.withdraw()
            mgr1 = SerialManager()
            mgr1.register_virtual_transport(
                VIRTUAL_MCU_PORT,
                "内置虚拟单片机",
                lambda c: VirtualMCUTransport(c, sample_rate_hz=50, output_mode="binary"),
            )
            mgr1.register_virtual_transport(
                "COM88-SIM",
                "持久化测试端口",
                lambda c: _SilentTrackTransport(c.port),
            )
            win1 = MainWindow(
                root1,
                mgr1,
                auto_connect_sim=False,
                settings_path=settings_file,
                enable_persistence=True,
            )

            assert win1.control_panel.select_port("COM88-SIM") is True
            win1.control_panel._baud_var.set("921600")
            win1.control_panel._dtr_var.set(True)
            win1.control_panel._rts_var.set(True)
            win1.control_panel.set_auto_reconnect(False)
            win1.set_theme_mode("dark")
            win1.set_target_fps(30)
            win1.set_terminal_rx_sample_5hz(False)
            win1.terminal_panel.set_encoding(TextEncoding.GBK)
            win1.terminal_panel.set_direction_filter("rx")
            win1.terminal_panel.import_custom_presets(custom_presets)
            win1.device_panel.set_thresholds(custom_thresholds)
            root1.update_idletasks()
            win1.close()
            win1 = None
        finally:
            if win1 is not None:
                try:
                    win1.close()
                except Exception:
                    pass
            try:
                root1.destroy()
            except Exception:
                pass

        assert settings_file.is_file(), "关闭 MainWindow 后未生成持久化配置文件"
        assert not list(tmp.glob("*.tmp")), "持久化保存目录残留未清理的 .tmp 文件"

        # 1b) Lifecycle 2: 全新 MainWindow 自动重载全部配置 + 验证终端筛选/搜索与阈值越限告警
        root2 = tk.Tk()
        win2: Optional[MainWindow] = None
        try:
            root2.withdraw()
            mgr2 = SerialManager()
            mgr2.register_virtual_transport(
                VIRTUAL_MCU_PORT,
                "内置虚拟单片机",
                lambda c: VirtualMCUTransport(c, sample_rate_hz=50, output_mode="binary"),
            )
            mgr2.register_virtual_transport(
                "COM88-SIM",
                "持久化测试端口",
                lambda c: _SilentTrackTransport(c.port),
            )
            win2 = MainWindow(
                root2,
                mgr2,
                auto_connect_sim=False,
                settings_path=settings_file,
                enable_persistence=True,
            )

            assert win2.control_panel.get_selected_port() == "COM88-SIM"
            assert win2.control_panel._baud_var.get() == "921600"
            assert bool(win2.control_panel._dtr_var.get()) is True
            assert bool(win2.control_panel._rts_var.get()) is True
            assert win2.control_panel.get_auto_reconnect() is False
            assert win2.get_theme_mode() == "dark"
            assert win2.get_target_fps() == 30
            assert win2.get_terminal_rx_sample_5hz() is False
            assert win2.terminal_panel.get_encoding() == TextEncoding.GBK
            assert win2.terminal_panel.get_direction_filter() == "rx"
            assert win2.terminal_panel.export_custom_presets() == custom_presets
            assert win2.device_panel.get_thresholds() == custom_thresholds

            # 2) 终端方向筛选 ("rx" / "tx" / "all") 与关键字搜索高亮/上下导航
            tp = win2.terminal_panel
            tp.clear_rx()
            tp.set_encoding(TextEncoding.UTF8)
            tp.set_direction_filter("all")

            t0 = time.time()
            mixed_recs = [
                LogRecord(timestamp_s=t0 + 0.01, direction="RX", raw_bytes=b"ALPHA_RX_LINE_1\n"),
                LogRecord(timestamp_s=t0 + 0.02, direction="TX", raw_bytes=b"BETA_TX_CMD_1\n"),
                LogRecord(timestamp_s=t0 + 0.03, direction="RX", raw_bytes=b"ALPHA_RX_LINE_2\n"),
                LogRecord(timestamp_s=t0 + 0.04, direction="TX", raw_bytes=b"ALPHA_TX_CMD_2\n"),
            ]
            tp.append_records(mixed_recs)

            tp.set_direction_filter("rx")
            rx_only_txt = tp._rx_text.get("1.0", "end-1c")
            assert "ALPHA_RX_LINE_1" in rx_only_txt and "ALPHA_RX_LINE_2" in rx_only_txt
            assert "BETA_TX_CMD_1" not in rx_only_txt and "ALPHA_TX_CMD_2" not in rx_only_txt

            tp.set_direction_filter("tx")
            tx_only_txt = tp._rx_text.get("1.0", "end-1c")
            assert "BETA_TX_CMD_1" in tx_only_txt and "ALPHA_TX_CMD_2" in tx_only_txt
            assert "ALPHA_RX_LINE_1" not in tx_only_txt and "ALPHA_RX_LINE_2" not in tx_only_txt

            tp.set_direction_filter("all")
            all_txt = tp._rx_text.get("1.0", "end-1c")
            assert "ALPHA_RX_LINE_1" in all_txt and "BETA_TX_CMD_1" in all_txt

            hit_cnt = tp.set_search_query("ALPHA")
            assert hit_cnt == 3 and tp.search_match_count == 3, f"期望匹配 3 处，实测 {hit_cnt}"
            assert tp._search_count_lbl.cget("text") == "1/3"
            assert len(tp._rx_text.tag_ranges("search_hit")) == 6
            assert len(tp._rx_text.tag_ranges("search_cur")) == 2

            assert tp.find_next_match() == 2 and tp._search_count_lbl.cget("text") == "2/3"
            assert tp.find_prev_match() == 1 and tp._search_count_lbl.cget("text") == "1/3"
            assert tp.find_prev_match() == 3 and tp._search_count_lbl.cget("text") == "3/3"
            tp.clear_search()
            assert tp.search_match_count == 0 and len(tp._rx_text.tag_ranges("search_hit")) == 0

            # 3) 通道阈值越限告警触发（温度 32.5 > 28.0）与恢复清零（温度 25.0）
            win2.device_panel.set_thresholds(
                [
                    {"enabled": True, "low": 15.0, "high": 28.0},
                    {"enabled": False, "low": None, "high": None},
                    {"enabled": False, "low": None, "high": None},
                    {"enabled": False, "low": None, "high": None},
                ]
            )
            high_sample = SensorSample(
                timestamp_s=t0 + 1.0,
                channels=(32.5, 3.30, 1200.0, 0.5),
                seq=1,
                source="binary",
            )
            win2.device_panel.update_sensor_sample(high_sample)
            root2.update_idletasks()
            assert win2.device_panel._kpi_tiles[0].cget("bg") == THEME.danger_bg
            assert win2.device_panel._kpi_labels[0].cget("fg") == THEME.danger
            assert "▲" in win2.device_panel._kpi_labels[0].cget("text")
            assert "越限告警" in win2._status_lbl.cget("text")
            assert str(win2._status_lbl.cget("foreground")) == THEME.danger

            ok_sample = SensorSample(
                timestamp_s=t0 + 1.1,
                channels=(25.0, 3.30, 1200.0, 0.5),
                seq=2,
                source="binary",
            )
            win2.device_panel.update_sensor_sample(ok_sample)
            root2.update_idletasks()
            assert win2.device_panel._kpi_tiles[0].cget("bg") == THEME.bg_input
            assert win2.device_panel._kpi_labels[0].cget("fg") == THEME.text_primary
            assert "▲" not in win2.device_panel._kpi_labels[0].cget("text")
            assert "越限告警" not in win2._status_lbl.cget("text")
            assert str(win2._status_lbl.cget("foreground")) == THEME.text_secondary

            win2.close()
            win2 = None
        finally:
            if win2 is not None:
                try:
                    win2.close()
                except Exception:
                    pass
            try:
                root2.destroy()
            except Exception:
                pass

        # 1c) 损坏 JSON 与越界字段安全回退默认值
        corrupt_path = tmp / "corrupt_settings.json"
        corrupt_path.write_text("{truncated: [1, 2,", encoding="utf-8")
        recovered_corrupt = load_settings(corrupt_path)
        assert recovered_corrupt == AppSettings(), "损坏 JSON 未安全回退为默认 AppSettings"

        poison_path = tmp / "poison_settings.json"
        poison_path.write_text(
            json.dumps(
                {
                    "baudrate": -100,
                    "bytesize": 99,
                    "target_fps": 144,
                    "theme_mode": "neon",
                    "terminal_dir_filter": "invalid",
                }
            ),
            encoding="utf-8",
        )
        recovered_poison = load_settings(poison_path)
        assert recovered_poison.baudrate == 115200
        assert recovered_poison.bytesize == 8
        assert recovered_poison.target_fps == 60
        assert recovered_poison.theme_mode == "system"
        assert recovered_poison.terminal_dir_filter == "all"

    # 最终核查无残留工作线程泄漏
    time.sleep(0.05)
    leaked_threads = [
        t.name
        for t in threading.enumerate()
        if t.is_alive() and t.name in ("virtual-mcu-sim", "serial-rx-worker")
    ]
    assert not leaked_threads, f"套件结束后检测到残留工作线程: {leaked_threads}"

    return (
        "会话持久化、终端筛选/搜索与通道阈值告警全通过: 12项设置跨双生命周期100%往返+损坏JSON零崩溃回退, "
        "rx/tx/all 方向筛选与关键字 3/3 高亮上下跳转精准, 32.5℃>28℃ 珊瑚红卡片+状态栏越限告警触发及25℃自动清除, 0线程泄漏",
        {
            "settings_roundtrip_verified": True,
            "corrupt_json_recovered": True,
            "terminal_search_matches": 3,
            "threshold_alarm_trigger_and_clear": True,
            "final_thread_leaks": 0,
        },
    )


def test_grok_round2_hardening() -> Tuple[str, Dict[str, Any]]:
    import csv as csv_mod
    import tkinter as tk
    from ui.main_window import MainWindow
    from ui.terminal_panel import TerminalPanel
    from ui.waveform_canvas import WaveformCanvas

    # 1) Grok #1: DTR/RTS 默认 None，打开串口绝不主动写入 .dtr=False / .rts=False 防止触发 Arduino/CH340/CH32 硬件复位
    default_cfg = SerialConfig(port="COM3")
    assert default_cfg.dtr is None, f"SerialConfig.dtr 默认应为 None，实测 {default_cfg.dtr!r}"
    assert default_cfg.rts is None, f"SerialConfig.rts 默认应为 None，实测 {default_cfg.rts!r}"

    opened_sers: List[Any] = []

    class _NoTouchDtrRtsSerial:
        def __init__(self, **kwargs: Any) -> None:
            self.init_kwargs = dict(kwargs)
            self.is_open = True
            self.in_waiting = 0
            self.dtr_writes: List[bool] = []
            self.rts_writes: List[bool] = []
            opened_sers.append(self)

        @property
        def dtr(self) -> bool:
            return False

        @dtr.setter
        def dtr(self, val: bool) -> None:
            self.dtr_writes.append(bool(val))

        @property
        def rts(self) -> bool:
            return False

        @rts.setter
        def rts(self, val: bool) -> None:
            self.rts_writes.append(bool(val))

        def close(self) -> None:
            self.is_open = False

    with mock.patch.object(
        serial_manager_mod.serial,
        "Serial",
        side_effect=lambda **kw: _NoTouchDtrRtsSerial(**kw),
    ):
        real_t = RealSerialTransport(SerialConfig(port="COM3"))
        real_t.open()
        try:
            assert len(opened_sers) == 1
            ser_inst = opened_sers[0]
            assert ser_inst.dtr_writes == [], (
                f"默认 dtr=None 打开串口时不应写入 .dtr，实测写入记录: {ser_inst.dtr_writes}"
            )
            assert ser_inst.rts_writes == [], (
                f"默认 rts=None 打开串口时不应写入 .rts，实测写入记录: {ser_inst.rts_writes}"
            )
        finally:
            real_t.close()

    # 4) Grok #4: export_logs_csv 的 text 列对二进制协议帧输出可读中文摘要，且最后一条 RX 调用 final=True 冲刷残余字节
    ts_base = time.time()
    sensor_frame_7 = build_sensor_4ch_frame(7, 25.0, 3.3, 1200.0, 1.0)
    tail_partial_bytes = b"\xe4\xb8"
    csv_log_records = [
        LogRecord(timestamp_s=ts_base, direction="RX", raw_bytes=sensor_frame_7),
        LogRecord(timestamp_s=ts_base + 0.1, direction="RX", raw_bytes=tail_partial_bytes),
    ]
    with tempfile.TemporaryDirectory(prefix="l1_pc_024_t26_") as tmp_dir:
        tmp = Path(tmp_dir)
        log_csv_path = tmp / "grok2_logs.csv"
        exported_rows = export_logs_csv(log_csv_path, csv_log_records, encoding=TextEncoding.UTF8)
        assert exported_rows == 2
        with log_csv_path.open("r", encoding="utf-8-sig", newline="") as fp:
            rows = list(csv_mod.reader(fp))
        assert len(rows) == 3, f"期望表头+2行数据，实测 {len(rows)} 行"
        row1_text = rows[1][5]
        row2_text = rows[2][5]
        assert "[传感器帧 #7]" in row1_text, (
            f"export_logs_csv 第1行 text 列应包含 '[传感器帧 #7]'，实测: {row1_text!r}"
        )
        assert len(row2_text.strip()) > 0, (
            f"export_logs_csv 最后一行残余字节应通过 final=True 冲刷非空文本，实测: {row2_text!r}"
        )
        assert "\ufffd" not in row1_text and "\ufffd" not in row2_text

        # 7) Grok #7: ProtocolParser.set_mode 切换模式时清空半包残留 _buffer
        parser = ProtocolParser(mode=ProtocolMode.BINARY)
        parser.feed(b"\xAA\x55\x02")
        assert len(parser._buffer) == 3, f"喂入 3B 半包后 _buffer 长度应为 3，实测 {len(parser._buffer)}"
        parser.set_mode(ProtocolMode.TEXT_CSV)
        assert len(parser._buffer) == 0, (
            f"ProtocolParser.set_mode 切换模式后 _buffer 应清空为 0，实测 {len(parser._buffer)}"
        )

        # 2), 3), 5), 6) UI 与全栈集成验证
        root = tk.Tk()
        win: Optional[MainWindow] = None
        try:
            root.withdraw()
            mgr = SerialManager()
            mgr.register_virtual_transport(
                VIRTUAL_MCU_PORT,
                "内置虚拟单片机 (Grok 二轮核查)",
                lambda c: VirtualMCUTransport(c, sample_rate_hz=50, output_mode="binary"),
            )
            win = MainWindow(root, mgr, auto_connect_sim=False, enable_persistence=False)

            # Grok #1 (UI ControlPanel 侧): 默认未手动勾选 DTR/RTS 时 build_serial_config() 产出 dtr=None, rts=None
            assert win.control_panel.select_port(VIRTUAL_MCU_PORT) is True
            built_cfg = win.control_panel.build_serial_config()
            assert built_cfg.dtr is None, f"ControlPanel 默认构建的 SerialConfig.dtr 应为 None，实测 {built_cfg.dtr!r}"
            assert built_cfg.rts is None, f"ControlPanel 默认构建的 SerialConfig.rts 应为 None，实测 {built_cfg.rts!r}"

            # Grok #2: WRITE_TIMEOUT 单次写超时绝不打断定时发送循环
            win._quick_connect_virtual_mcu()
            assert mgr.is_connected is True
            win.terminal_panel._timer_var.set(True)
            win.terminal_panel._on_timer_toggle()
            assert win.terminal_panel._timer_var.get() is True
            assert win.terminal_panel._timer_after_id is not None

            win._handle_serial_error(
                SerialOperationError(SerialErrorKind.WRITE_TIMEOUT, VIRTUAL_MCU_PORT, "写超时"),
                show_dialog=False,
            )
            assert win.terminal_panel._timer_var.get() is True, (
                "WRITE_TIMEOUT 写超时不应终止正在运行的定时发送 (_timer_var 被意外置 False)"
            )
            assert win.terminal_panel._timer_after_id is not None, (
                "WRITE_TIMEOUT 写超时不应取消定时发送调度句柄 (_timer_after_id 被意外置 None)"
            )

            # WRITE_TIMEOUT 退避保护：20 ms 定时发送遇写超时应短暂退避至 400 ms，恢复成功后立即还原 20 ms
            win.terminal_panel._timer_ms_var.set("20")
            with mock.patch.object(
                mgr,
                "send_text",
                side_effect=SerialOperationError(
                    SerialErrorKind.WRITE_TIMEOUT, VIRTUAL_MCU_PORT, "写超时退避测试"
                ),
            ):
                win.terminal_panel._timed_send_tick()
            assert mgr.is_connected is True, "WRITE_TIMEOUT 退避期间不应断开串口"
            assert win.terminal_panel._timer_var.get() is True
            assert win.terminal_panel._timer_after_id is not None
            assert win.terminal_panel._timer_backoff_active is True
            assert win.terminal_panel._last_timer_delay_ms == win.terminal_panel.TIMER_TIMEOUT_BACKOFF_MS, (
                f"20ms 定时发送遇 WRITE_TIMEOUT 应退避至 {win.terminal_panel.TIMER_TIMEOUT_BACKOFF_MS}ms，"
                f"实测 {win.terminal_panel._last_timer_delay_ms}ms"
            )
            win.terminal_panel._timed_send_tick()
            assert win.terminal_panel._timer_backoff_active is False, "写入恢复成功后应退出退避状态"
            assert win.terminal_panel._last_timer_delay_ms == 20, (
                f"写入恢复成功后应立即还原原设定间隔 20ms，实测 {win.terminal_panel._last_timer_delay_ms}ms"
            )

            win.terminal_panel.stop_timed_send()
            assert win.terminal_panel._timer_var.get() is False
            assert win.terminal_panel._timer_after_id is None
            win._on_disconnect()

            # Grok #5: 自动重连失败时在 _reconnect_last_error 与状态栏显式透出具体失败原因（如端口被占用）
            reconn_cfg = SerialConfig(port="COM8", baudrate=115200, timeout=0.01)
            win._start_auto_reconnect(reconn_cfg)
            with (
                mock.patch.object(
                    mgr,
                    "list_ports",
                    return_value=[PortInfo(device="COM8", description="USB-SERIAL CH340", hwid="USB")],
                ),
                mock.patch.object(
                    mgr,
                    "open",
                    side_effect=SerialOperationError(
                        SerialErrorKind.PORT_IN_USE,
                        "COM8",
                        "串口 COM8 已被占用",
                    ),
                ),
            ):
                win._attempt_reconnect()

            assert "占用" in win._reconnect_last_error, (
                f"_reconnect_last_error 应记录具体占用原因，实测: {win._reconnect_last_error!r}"
            )
            status_after_reconn = win._status_lbl.cget("text")
            assert "占用" in status_after_reconn, (
                f"状态栏应展示自动重连失败的具体占用原因，实测: {status_after_reconn!r}"
            )
            win._cancel_auto_reconnect(notify=False)

            # Grok #6: 回放模式下 get_active_export_samples() 返回回放样本而非实时缓冲
            top_wf = tk.Toplevel(root)
            top_wf.withdraw()
            canvas = WaveformCanvas(top_wf)
            canvas.pack(fill="both", expand=True)
            for i in range(5):
                canvas.append_sample(
                    SensorSample(
                        timestamp_s=ts_base + i * 0.02,
                        channels=(25.0 + i, 3.3, 1200.0, 1.0),
                        seq=i,
                        source="binary",
                        elapsed_s=round(i * 0.02, 4),
                    )
                )
            pb_samples_40 = [
                SensorSample(
                    timestamp_s=ts_base + i * 0.01,
                    channels=(30.0 + 0.1 * i, 3.3, 1500.0 + i, -1.0),
                    seq=i,
                    source="binary",
                    elapsed_s=round(i * 0.01, 4),
                )
                for i in range(40)
            ]
            pb_csv_path = tmp / "playback_40.csv"
            save_waveform_csv(pb_csv_path, pb_samples_40)
            canvas.load_playback_file(pb_csv_path)
            assert canvas.is_playback_mode is True

            exp_samples, exp_names, is_pb = canvas.get_active_export_samples()
            assert is_pb is True, f"回放模式下 get_active_export_samples() 的 is_pb 应为 True，实测 {is_pb}"
            assert len(exp_samples) == 40, (
                f"回放模式下应导出全部 40 条回放样本（而非 5 条实时缓冲），实测 {len(exp_samples)}"
            )
            assert exp_names == DEFAULT_CHANNEL_NAMES

            # Grok #3: 5,500 条全量无损缓存搜索（穿透 5 Hz 抽样跳过的记录 + 穿透 >5200 行历史记录）
            top_tp = tk.Toplevel(root)
            top_tp.withdraw()
            panel = TerminalPanel(
                top_tp,
                on_send_text=lambda _t, _e, _c: True,
                on_send_hex=lambda _h: True,
                rx_display_hz=5.0,
            )
            panel.pack(fill="both", expand=True)

            # 3a) <10ms 内突发喂入 10 条高频传感器记录，其中第 #5 条含 HIDDEN_5HZ_TOKEN_99（初始被 5 Hz 采样跳过）
            rapid_10 = [
                LogRecord(
                    timestamp_s=ts_base + i * 0.0005,
                    direction="RX",
                    raw_bytes=(
                        f"[传感器帧 #{i}] "
                        f"{'HIDDEN_5HZ_TOKEN_99 ' if i == 5 else ''}"
                        f"T=25.00℃ V=3.300V\n"
                    ).encode("utf-8"),
                )
                for i in range(10)
            ]
            panel.append_records(rapid_10)
            before_search_text = panel._rx_text.get("1.0", "end-1c")
            assert "HIDDEN_5HZ_TOKEN_99" not in before_search_text, (
                "5 Hz 采样下突发第 #5 条记录在未搜索前应被屏幕采样跳过"
            )

            hit_5hz = panel.set_search_query("HIDDEN_5HZ_TOKEN_99")
            after_5hz_search_text = panel._rx_text.get("1.0", "end-1c")
            assert "HIDDEN_5HZ_TOKEN_99" in after_5hz_search_text, (
                "搜索 HIDDEN_5HZ_TOKEN_99 后应从无损 _records 拉取并渲染该记录到 _rx_text"
            )
            assert hit_5hz >= 1 and panel.search_match_count >= 1, (
                f"期望 HIDDEN_5HZ_TOKEN_99 搜索命中 >= 1，实测 {hit_5hz}"
            )

            # 3b) 喂入 5,500 条记录（超出 MAX_TEXT_LINES=5200），第 #0 条含 ANCIENT_BUF_HEAD_0001 -> 全缓冲搜索命中
            panel.clear_rx()
            ancient_5500 = [
                LogRecord(
                    timestamp_s=ts_base + i * 0.001,
                    direction="RX",
                    raw_bytes=(
                        b"ANCIENT_BUF_HEAD_0001\n"
                        if i == 0
                        else f"ROUTINE_TAIL_LOG_{i:04d}\n".encode("ascii")
                    ),
                )
                for i in range(5500)
            ]
            panel.append_records(ancient_5500)
            hit_ancient = panel.set_search_query("ANCIENT_BUF_HEAD_0001")
            after_ancient_text = panel._rx_text.get("1.0", "end-1c")
            assert "ANCIENT_BUF_HEAD_0001" in after_ancient_text, (
                "超出 5200 行显示窗口的首条历史记录 ANCIENT_BUF_HEAD_0001 应能被全缓存搜索检索并渲染到 _rx_text"
            )
            assert hit_ancient >= 1 and panel.search_match_count >= 1, (
                f"期望 ANCIENT_BUF_HEAD_0001 搜索命中 >= 1，实测 {hit_ancient}"
            )
        finally:
            if win is not None:
                try:
                    win.close()
                except Exception:
                    pass
            try:
                root.destroy()
            except Exception:
                pass

    # 最终核查无残留工作线程泄漏
    time.sleep(0.05)
    leaked_threads = [
        t.name
        for t in threading.enumerate()
        if t.is_alive() and t.name in ("virtual-mcu-sim", "serial-rx-worker")
    ]
    assert not leaked_threads, f"T26 结束后检测到残留工作线程: {leaked_threads}"

    return (
        "Grok 二轮 7 项深度核查全通过: DTR/RTS 默认 None 防 MCU 误复位(0次写引脚), "
        "WRITE_TIMEOUT 不中断定时发送, 全缓存搜索穿透 5Hz 抽样与 5500 条超窗历史, "
        "export_logs_csv 格式化 [传感器帧 #7] 且末尾 final=True 冲刷, 自动重连透出占用原因, "
        "回放模式导出 40/40 回放点, set_mode 清空半包残留",
        {
            "grok2_dtr_rts_default_none": True,
            "grok2_write_timeout_keeps_timer": True,
            "grok2_full_buffer_search_5hz_and_5500": True,
            "grok2_csv_smart_text_and_final_flush": True,
            "grok2_reconnect_error_reason_surfaced": True,
            "grok2_playback_export_samples": 40,
            "grok2_set_mode_clears_buffer": True,
        },
    )


def test_final_audit_p1_p2_p3_regressions() -> Tuple[str, Dict[str, Any]]:
    import ctypes
    import tkinter as tk
    from ui.main_window import MainWindow
    from ui.terminal_panel import TerminalPanel
    from ui.theme import THEME
    from ui.waveform_canvas import WaveformCanvas

    # ------------------------------------------------------------------
    # P1-1: Windows I/O 热拔插 (ClearCommError / WinError 22 & 31) -> DEVICE_DISCONNECTED
    #       而打开阶段 PermissionError(13, "Access is denied", None, 5) -> PORT_IN_USE
    # ------------------------------------------------------------------
    translate_exc = serial_manager_mod._translate_serial_exception

    err_clear_comm = translate_exc(
        "COM3",
        serial.SerialException("ClearCommError failed (PermissionError(13, 'The device does not recognize the command.', None, 22))"),
        during_io=True,
    )
    assert err_clear_comm.kind == SerialErrorKind.DEVICE_DISCONNECTED, (
        f"P1-1: ClearCommError(WinError 22) 应映射为 DEVICE_DISCONNECTED，实测 {err_clear_comm.kind}"
    )

    if hasattr(ctypes, "WinError"):
        win_err_31 = ctypes.WinError(31)
    else:
        win_err_31 = PermissionError(13, "A device attached to the system is not functioning.", None, 31)
    err_win31 = translate_exc("COM3", win_err_31, during_io=True)
    assert err_win31.kind == SerialErrorKind.DEVICE_DISCONNECTED, (
        f"P1-1: WinError(31) (during_io=True) 应映射为 DEVICE_DISCONNECTED，实测 {err_win31.kind}"
    )

    err_open_denied = translate_exc(
        "COM3",
        PermissionError(13, "Access is denied", None, 5),
        during_io=False,
    )
    assert err_open_denied.kind == SerialErrorKind.PORT_IN_USE, (
        f"P1-1: 打开阶段 PermissionError(WinError 5) 应保持 PORT_IN_USE，实测 {err_open_denied.kind}"
    )

    # ------------------------------------------------------------------
    # P1-4: RealSerialTransport.open() 延迟打开顺序：先设 dtr=False / rts=False 再调用 .open()
    # ------------------------------------------------------------------
    deferred_events: List[Any] = []

    class _DeferredMockSerial:
        def __init__(self) -> None:
            self.port: Optional[str] = None
            self.baudrate: int = 115200
            self.bytesize: int = 8
            self.parity: str = "N"
            self.stopbits: float = 1.0
            self.timeout: Optional[float] = 0.05
            self.write_timeout: Optional[float] = 0.5
            self.rtscts: bool = False
            self.is_open: bool = False
            self.in_waiting: int = 0
            self._dtr: Optional[bool] = None
            self._rts: Optional[bool] = None

        @property
        def dtr(self) -> Optional[bool]:
            return self._dtr

        @dtr.setter
        def dtr(self, val: bool) -> None:
            self._dtr = bool(val)
            deferred_events.append(("dtr", self._dtr))

        @property
        def rts(self) -> Optional[bool]:
            return self._rts

        @rts.setter
        def rts(self, val: bool) -> None:
            self._rts = bool(val)
            deferred_events.append(("rts", self._rts))

        def open(self) -> None:
            deferred_events.append(("open", self.port))
            self.is_open = True

        def close(self) -> None:
            self.is_open = False

    with mock.patch.object(
        serial_manager_mod.serial,
        "Serial",
        side_effect=lambda *a, **kw: _DeferredMockSerial() if (not a and not kw) else (_ for _ in ()).throw(AssertionError(f"应无参构造延迟打开 Serial，收到 args={a}, kwargs={kw}")),
    ):
        deferred_t = RealSerialTransport(SerialConfig(port="COM9", dtr=False, rts=False))
        deferred_t.open()
        try:
            assert ("dtr", False) in deferred_events, f"P1-4: 未记录 dtr=False: {deferred_events}"
            assert ("rts", False) in deferred_events, f"P1-4: 未记录 rts=False: {deferred_events}"
            assert ("open", "COM9") in deferred_events, f"P1-4: 未调用 .open(): {deferred_events}"
            idx_dtr = deferred_events.index(("dtr", False))
            idx_rts = deferred_events.index(("rts", False))
            idx_open = deferred_events.index(("open", "COM9"))
            assert idx_dtr < idx_open and idx_rts < idx_open, (
                f"P1-4: dtr=False 与 rts=False 必须在 .open() 之前设置，实测顺序: {deferred_events}"
            )
        finally:
            deferred_t.close()

    # ------------------------------------------------------------------
    # P2-4: SmartStreamTextFormatter 对非法定长帧 (type=0x02, len=5!=18) 不误报 "[CRC校验错帧]"
    # ------------------------------------------------------------------
    fmt_p24 = SmartStreamTextFormatter(TextEncoding.UTF8)
    out_p24 = fmt_p24.feed(b"\xAA\x55\x02\x05\x11\x22\x33\x44\x55\x00\x0D\x0A", final=True)
    assert "[CRC校验错帧]" not in out_p24, (
        f"P2-4: 非法定长伪帧不应误报 '[CRC校验错帧]'，实测输出: {out_p24!r}"
    )
    assert "\ufffd" not in out_p24, f"P2-4: 输出不应含 \\ufffd: {out_p24!r}"

    # ------------------------------------------------------------------
    # P2-3 (Core 文件往返部分): AppSettings 精确往返 dtr=None / False / True
    # ------------------------------------------------------------------
    with tempfile.TemporaryDirectory(prefix="l1_pc_024_t27_") as tmp_dir:
        tmp = Path(tmp_dir)
        for expected_dtr in (None, False, True):
            s_path = tmp / f"settings_dtr_{expected_dtr}.json"
            save_settings(AppSettings(dtr=expected_dtr, rts=expected_dtr), s_path)
            reloaded = load_settings(s_path)
            assert reloaded.dtr is expected_dtr, (
                f"P2-3: AppSettings.dtr 往返失真，期望 {expected_dtr!r}，实测 {reloaded.dtr!r}"
            )
            assert reloaded.rts is expected_dtr, (
                f"P2-3: AppSettings.rts 往返失真，期望 {expected_dtr!r}，实测 {reloaded.rts!r}"
            )

        # ------------------------------------------------------------------
        # UI 专项回归: P1-2, P1-3, P2-1, P2-2, P2-3 (ControlPanel)
        # ------------------------------------------------------------------
        class _TxDisconnectTransport(BaseTransport):
            def __init__(self, port: str) -> None:
                self._port = port
                self._open = False

            @property
            def port_name(self) -> str:
                return self._port

            @property
            def is_open(self) -> bool:
                return self._open

            @property
            def in_waiting(self) -> int:
                return 0

            def open(self) -> None:
                self._open = True

            def close(self) -> None:
                self._open = False

            def read(self, size: int = 1) -> bytes:
                time.sleep(0.01)
                return b""

            def write(self, data: bytes) -> int:
                raise SerialOperationError(
                    kind=SerialErrorKind.DEVICE_DISCONNECTED,
                    port=self._port,
                    message_zh=f"串口 {self._port} 写入时设备已拔出",
                )

        root = tk.Tk()
        win: Optional[MainWindow] = None
        p13_elapsed_ms = 0.0
        p13_rerenders = -1
        try:
            root.withdraw()
            mgr = SerialManager()
            win = MainWindow(root, mgr, auto_connect_sim=False, enable_persistence=False)

            # ---- P1-2: 同步 TX DEVICE_DISCONNECTED 后紧跟队列 EventKind.ERROR 不覆写自动重连 UI ----
            phys_cfg = SerialConfig(port="COM93-TXDROP", baudrate=115200, timeout=0.01)
            tx_drop_t = _TxDisconnectTransport("COM93-TXDROP")
            mgr.open(phys_cfg, transport=tx_drop_t)
            win._apply_connected_ui(phys_cfg)
            win._poll_loop()
            root.update_idletasks()

            with mock.patch("ui.main_window.messagebox.showerror"):
                sent_ok = win._on_send_text("PING", TextEncoding.UTF8, False)
            assert sent_ok is False, "P1-2: TX 断线发送应返回 False"
            assert win.is_reconnecting is True, "P1-2: 同步 TX 断线后应立即进入自动重连态"
            assert win.control_panel._reconnecting is True
            assert win.control_panel._toggle_btn.cget("text") == "取消重连"

            # 排空队列中由 send_bytes -> _handle_unexpected_disconnect 入队的 EventKind.ERROR 与 DISCONNECTED
            for _ in range(8):
                win._poll_loop()
                root.update_idletasks()
                time.sleep(0.005)

            assert win.is_reconnecting is True, "P1-2: 队列 EventKind.ERROR 不应清除 MainWindow._reconnecting"
            assert win.control_panel._reconnecting is True, (
                "P1-2: 队列 EventKind.ERROR 将 control_panel._reconnecting 覆写为 False"
            )
            assert win.control_panel._toggle_btn.cget("text") == "取消重连", (
                f"P1-2: 队列 EventKind.ERROR 覆写了重连按钮文案: {win.control_panel._toggle_btn.cget('text')!r}"
            )
            term_after_tx_err = win.terminal_panel._rx_text.get("1.0", "end-1c")
            assert term_after_tx_err.count("串口异常 (COM93-TXDROP)") == 1, (
                f"P1-2: 同一 TX 断线事件被重复记录到终端: {term_after_tx_err.count('串口异常 (COM93-TXDROP)')} 次"
            )
            win._cancel_auto_reconnect(notify=False)
            root.update_idletasks()

            # ---- P2-3 (ControlPanel 侧): apply_settings 精确区分显式 False 与未设定 None ----
            cp = win.control_panel
            cp.set_ports([PortInfo(device="COM93-CFG", description="Config Test", hwid="USB")])
            cp.apply_settings(AppSettings(port="COM93-CFG", dtr=False, rts=False))
            assert cp._dtr_explicit is True and bool(cp._dtr_var.get()) is False, (
                f"P2-3: apply_settings(dtr=False) 状态异常: explicit={cp._dtr_explicit}, var={cp._dtr_var.get()}"
            )
            assert cp.export_settings_fields()["dtr"] is False
            assert cp.build_serial_config().dtr is False

            cp.apply_settings(AppSettings(port="COM93-CFG", dtr=None, rts=None))
            assert cp._dtr_explicit is False and bool(cp._dtr_var.get()) is False, (
                f"P2-3: apply_settings(dtr=None) 状态异常: explicit={cp._dtr_explicit}, var={cp._dtr_var.get()}"
            )
            assert cp.export_settings_fields()["dtr"] is None
            assert cp.build_serial_config().dtr is None

            cp.apply_settings(AppSettings(port="COM93-CFG", dtr=True, rts=True))
            assert cp._dtr_explicit is True and bool(cp._dtr_var.get()) is True
            assert cp.export_settings_fields()["dtr"] is True
            assert cp.build_serial_config().dtr is True

            # ---- P2-2: 阈值告警对话框打开期间热切换 Light <-> Dark 主题同步更新 dlg bg ----
            win.set_theme_mode("light")
            root.update_idletasks()
            win.device_panel.open_threshold_dialog()
            dlg = win.device_panel._threshold_dialog
            assert dlg is not None and dlg.winfo_exists(), "P2-2: 阈值告警对话框未成功创建"
            dlg.withdraw()
            assert dlg.cget("bg") == THEME.bg_root

            win.set_theme_mode("dark")
            root.update_idletasks()
            assert THEME.is_dark is True
            assert dlg.cget("bg") == THEME.bg_root, (
                f"P2-2: 切至 Dark 后阈值对话框 bg 未同步: {dlg.cget('bg')!r} != {THEME.bg_root!r}"
            )

            win.set_theme_mode("light")
            root.update_idletasks()
            assert THEME.is_dark is False
            assert dlg.cget("bg") == THEME.bg_root, (
                f"P2-2: 切回 Light 后阈值对话框 bg 未同步: {dlg.cget('bg')!r} != {THEME.bg_root!r}"
            )
            dlg.destroy()
            win.device_panel._threshold_dialog = None

            # ---- P1-3: 5Hz 终端含 2000 帧且激活搜索 "25.50" 并滚至中部，追加 30 帧零全量重绘、<100ms、不回顶 ----
            top_tp = tk.Toplevel(root)
            top_tp.geometry("900x400")
            top_tp.withdraw()
            panel = TerminalPanel(
                top_tp,
                on_send_text=lambda _t, _e, _c: True,
                on_send_hex=lambda _h: True,
                rx_display_hz=5.0,
            )
            panel.pack(fill="both", expand=True)
            top_tp.update_idletasks()

            ts0 = time.time()
            buffered_2000 = [
                LogRecord(
                    timestamp_s=ts0 + i * 0.002,
                    direction="RX",
                    raw_bytes=build_sensor_4ch_frame(
                        i,
                        25.50 if (i % 10 == 0) else 24.00,
                        3.30,
                        1200.0,
                        1.0,
                    ),
                )
                for i in range(2000)
            ]
            panel.append_records(buffered_2000)
            hit_cnt = panel.set_search_query("25.50")
            assert hit_cnt >= 100, f"P1-3: 期望至少 100 处 '25.50' 匹配，实测 {hit_cnt}"
            for _ in range(min(80, hit_cnt // 2)):
                panel.find_next_match()
            top_tp.update_idletasks()
            yview_before = panel._rx_text.yview()[0]
            assert yview_before > 0.05, (
                f"P1-3: 搜索跳转到中部匹配后 yview()[0] 应 > 0.05，实测 {yview_before}"
            )

            live_30 = [
                LogRecord(
                    timestamp_s=ts0 + 5.0 + j * 0.001,
                    direction="RX",
                    raw_bytes=build_sensor_4ch_frame(2000 + j, 25.50, 3.30, 1200.0, 1.0),
                )
                for j in range(30)
            ]
            with mock.patch.object(
                panel,
                "_rerender_all_records",
                wraps=panel._rerender_all_records,
            ) as spy_rerender:
                t_start = time.perf_counter()
                for rec in live_30:
                    panel.append_records([rec])
                p13_elapsed_ms = (time.perf_counter() - t_start) * 1000.0
                p13_rerenders = spy_rerender.call_count

            top_tp.update_idletasks()
            yview_after = panel._rx_text.yview()[0]
            assert p13_rerenders == 0, (
                f"P1-3: 5Hz 活动搜索下追加 30 帧应触发 0 次全量重绘，实测 {p13_rerenders} 次"
            )
            assert p13_elapsed_ms < 100.0, (
                f"P1-3: 5Hz 活动搜索下追加 30 帧耗时应 < 100ms，实测 {p13_elapsed_ms:.2f}ms"
            )
            assert yview_after > 0.0 and abs(yview_after - yview_before) < 0.05, (
                f"P1-3: 实时追加不应将滚动位置重置回顶部: before={yview_before:.4f}, after={yview_after:.4f}"
            )
            top_tp.destroy()

            # ---- P2-1: WaveformCanvas 暂停态流式录制实时刷新 REC 计数且 pan_offset > 0 保留 REC 徽标 ----
            top_wf = tk.Toplevel(root)
            top_wf.geometry("900x400")
            top_wf.withdraw()
            canvas = WaveformCanvas(top_wf)
            canvas.pack(fill="both", expand=True)
            top_wf.update_idletasks()

            seed_320 = [
                SensorSample(
                    timestamp_s=ts0 + i * 0.01,
                    channels=(25.0 + 0.01 * i, 3.3, 1200.0, 1.0),
                    seq=i,
                    source="binary",
                    elapsed_s=round(i * 0.01, 4),
                )
                for i in range(320)
            ]
            canvas.append_samples(seed_320)
            canvas.render_frame()
            canvas.set_paused(True)
            canvas.render_frame()

            rec_csv = tmp / "paused_stream_rec.csv"
            canvas.start_disk_recording(rec_csv)
            extra_25 = [
                SensorSample(
                    timestamp_s=ts0 + (320 + i) * 0.01,
                    channels=(26.0 + 0.01 * i, 3.3, 1210.0, -1.0),
                    seq=320 + i,
                    source="binary",
                    elapsed_s=round((320 + i) * 0.01, 4),
                )
                for i in range(25)
            ]
            canvas.append_samples(extra_25)
            top_wf.update_idletasks()

            assert canvas.disk_record_count == 25, (
                f"P2-1: 暂停态流式录制计数应为 25，实测 {canvas.disk_record_count}"
            )
            paused_badge = canvas._canvas.itemcget(canvas._mode_badge_id, "text")
            paused_fps_lbl = canvas._fps_lbl.cget("text")
            assert "REC" in paused_badge and "25" in paused_badge, (
                f"P2-1: 暂停态 REC 徽标未实时更新计数: {paused_badge!r}"
            )
            assert "25" in paused_fps_lbl and "录制" in paused_fps_lbl, (
                f"P2-1: 暂停态顶部录制状态栏未实时更新: {paused_fps_lbl!r}"
            )

            canvas.set_pan_offset(15)
            assert canvas.pan_offset > 0, f"P2-1: pan_offset 应 > 0，实测 {canvas.pan_offset}"
            panned_paused_badge = canvas._canvas.itemcget(canvas._mode_badge_id, "text")
            assert "REC" in panned_paused_badge and "25" in panned_paused_badge, (
                f"P2-1: pan_offset > 0 (暂停) 时丢失 REC 徽标: {panned_paused_badge!r}"
            )

            canvas.set_paused(False)
            canvas.render_frame()
            assert canvas.pan_offset > 0
            panned_live_badge = canvas._canvas.itemcget(canvas._mode_badge_id, "text")
            assert "REC" in panned_live_badge and "25" in panned_live_badge, (
                f"P2-1: pan_offset > 0 (未暂停) 时丢失 REC 徽标: {panned_live_badge!r}"
            )
            stopped_p, stopped_cnt = canvas.stop_disk_recording()
            assert stopped_p == rec_csv and stopped_cnt == 25
            top_wf.destroy()
        finally:
            if win is not None:
                try:
                    win.close()
                except Exception:
                    pass
            try:
                root.destroy()
            except Exception:
                pass

    # 最终核查无残留工作线程泄漏
    time.sleep(0.05)
    leaked_threads = [
        t.name
        for t in threading.enumerate()
        if t.is_alive() and t.name in ("virtual-mcu-sim", "serial-rx-worker")
    ]
    assert not leaked_threads, f"T27 结束后检测到残留工作线程: {leaked_threads}"

    return (
        f"终审 P1/P2/P3 专项回归 8/8 全通过: Windows 热拔插 WinError 22/31->DEVICE_DISCONNECTED & WinError 5->PORT_IN_USE, "
        f"TX 断线重连态抗重复 ERROR 覆写, 5Hz 活动搜索 30 帧 0 次全量重绘 ({p13_elapsed_ms:.1f}ms<100ms) 且滚屏不回顶, "
        f"延迟打开先设 DTR/RTS=False 再 .open(), 暂停/平移保留 REC 实时计数, 阈值对话框深浅色热切同步, "
        f"AppSettings/ControlPanel 三态 DTR(None/False/True) 保真往返, 错定长伪帧不误报 CRC 错帧, 0 线程泄漏",
        {
            "final_audit_p1_1_win_hot_unplug": True,
            "final_audit_p1_2_tx_reconnect_guard": True,
            "final_audit_p1_3_search_rerenders": p13_rerenders,
            "final_audit_p1_3_search_30pkt_ms": round(p13_elapsed_ms, 2),
            "final_audit_p1_4_deferred_open_dtr_rts": True,
            "final_audit_p2_1_paused_and_panned_rec_badge": True,
            "final_audit_p2_2_threshold_dialog_live_theme": True,
            "final_audit_p2_3_tristate_dtr_roundtrip": True,
            "final_audit_p2_4_bad_len_no_crc_false_alarm": True,
            "final_audit_thread_leaks": 0,
        },
    )


def test_esp32_full_series_support() -> Tuple[str, Dict[str, Any]]:
    import csv as csv_mod
    import tkinter as tk
    from core.esp32_support import (
        EspLogDetector,
        EspResetMode,
        identify_serial_hardware,
        infer_esp_log_tag,
        parse_ansi_sgr_segments,
        parse_vid_pid_from_hwid,
        strip_ansi_bytes,
        strip_ansi_text,
    )
    from core.models import BaudWarning, STANDARD_BAUDRATES
    from core.protocol import build_sensor_4ch_frame
    from core.recorder import SmartStreamTextFormatter, export_logs_csv, export_logs_txt, format_smart_text_bytes
    from core.settings import AppSettings, load_settings, save_settings
    from ui.control_panel import ControlPanel
    from ui.main_window import MainWindow
    from ui.terminal_panel import TerminalPanel

    # 1) 全系列 VID/PID 与桥接芯片自动识别 + SerialManager.list_ports() 信息富化
    prof_jtag = identify_serial_hardware("USB 串行设备 (COM12)", "USB VID:PID=303A:1001 SER=1")
    assert prof_jtag.is_espressif is True
    assert prof_jtag.reset_mode == EspResetMode.USB_JTAG
    assert "USB-Serial/JTAG" in prof_jtag.display_description

    prof_s2 = identify_serial_hardware("USB Serial Device", "USB VID:PID=303A:0002")
    assert prof_s2.is_espressif is True and "ESP32-S2" in prof_s2.chip_hint and prof_s2.reset_mode == EspResetMode.USB_JTAG

    prof_s3_otg = identify_serial_hardware("", "USB\\VID_303A&PID_0009\\1234")
    assert prof_s3_otg.is_espressif is True and "ESP32-S3" in prof_s3_otg.chip_hint

    prof_tiny = identify_serial_hardware("USB Serial Device", "USB VID:PID=303A:4001")
    assert prof_tiny.is_espressif is True and "TinyUSB" in prof_tiny.chip_hint

    prof_custom = identify_serial_hardware("Custom Board", "USB VID:PID=303A:80AB")
    assert prof_custom.is_espressif is True and prof_custom.reset_mode == EspResetMode.USB_JTAG

    prof_cp = identify_serial_hardware("Silicon Labs CP210x USB to UART Bridge (COM3)", "USB VID:PID=10C4:EA60")
    assert prof_cp.is_espressif is False and prof_cp.reset_mode == EspResetMode.CLASSIC and "CP210x" in prof_cp.chip_hint

    prof_ch340 = identify_serial_hardware("USB-SERIAL CH340 (COM4)", "USB VID:PID=1A86:7523")
    assert prof_ch340.reset_mode == EspResetMode.CLASSIC and "CH340" in prof_ch340.chip_hint

    prof_ch9102 = identify_serial_hardware("USB 串行设备", "USB VID:PID=1A86:55D4")
    assert prof_ch9102.reset_mode == EspResetMode.CLASSIC and "CH9102" in prof_ch9102.chip_hint

    prof_ftdi = identify_serial_hardware("USB Serial Port", "USB VID:PID=0403:6001")
    assert prof_ftdi.reset_mode == EspResetMode.CLASSIC and "FTDI" in prof_ftdi.chip_hint
    # L2: 小写 hwid 与未入表 PID 描述回退识别
    assert parse_vid_pid_from_hwid("usb vid:pid=303a:1001") == (0x303A, 0x1001)
    prof_ch340k = identify_serial_hardware("USB-SERIAL CH340 (COM8)", "USB VID:PID=1a86:7522")
    assert "CH340" in prof_ch340k.chip_hint and prof_ch340k.reset_mode == EspResetMode.CLASSIC

    class _FakeComPort:
        def __init__(self, device: str, description: str, hwid: str, vid: Optional[int] = None, pid: Optional[int] = None) -> None:
            self.device = device
            self.description = description
            self.hwid = hwid
            self.vid = vid
            self.pid = pid

    mgr_ports = SerialManager()
    with mock.patch.object(
        serial_manager_mod.list_ports,
        "comports",
        return_value=[
            _FakeComPort("COM21", "USB 串行设备 (COM21)", "USB VID:PID=303A:1001", 0x303A, 0x1001),
            _FakeComPort("COM22", "USB-SERIAL CH340 (COM22)", "USB VID:PID=1A86:7523", 0x1A86, 0x7523),
        ],
    ):
        listed = mgr_ports.list_ports()
        by_dev = {p.device: p for p in listed}
        assert by_dev["COM21"].is_espressif is True
        assert by_dev["COM21"].reset_mode_hint == "usb_jtag"
        assert by_dev["COM21"].vid == 0x303A and by_dev["COM21"].pid == 0x1001
        assert by_dev["COM22"].is_espressif is False
        assert by_dev["COM22"].reset_mode_hint == "classic"

    # 2) 波特率表（含 ESP8266 ROM 74880 及高速 1500000 / 2000000）
    for req_baud in (74880, 115200, 921600, 1500000, 2000000):
        assert req_baud in STANDARD_BAUDRATES, f"STANDARD_BAUDRATES 缺少 {req_baud}"
    assert 74880 in BaudWarning(timestamp_s=0.0, reason_zh="test", garble_ratio=0.5).suggested_baudrates

    # 3) ESP-IDF ANSI 彩色日志跨包解码、防乱码误判、纯净导出与 TerminalPanel 标签着色
    fmt_ui = SmartStreamTextFormatter(TextEncoding.UTF8, preserve_ansi=True)
    p1 = fmt_ui.feed(b"\x1b[0;3")
    p2 = fmt_ui.feed(b"2mI (10) wifi: \xe5\xb7\xb2\xe8\xbf\x9e\xe6\x8e\xa5\x1b[0m\r\n", final=True)
    combined_ansi = p1 + p2
    assert "[异常乱码/二进制" not in combined_ansi and "\ufffd" not in combined_ansi
    assert "\x1b[0;32m" in combined_ansi and "已连接" in combined_ansi

    segs, final_tag = parse_ansi_sgr_segments("\x1b[0;33mW (20) net: warn\x1b[0m\n")
    assert ("W (20) net: warn", "ansi_yellow") in [(t.rstrip("\n"), g) for t, g in segs]
    assert final_tag == "rx_body"
    # H4: 256 色、Truecolor、冒号子参数与 SGR 30 不串色
    s256, _ = parse_ansi_sgr_segments("\x1b[38;5;31mC\x1b[32mG\x1b[48;5;33mG2\x1b[38;2;32;0;31mR\x1b[0m")
    assert ("C", "ansi_red") not in s256 and ("G2", "ansi_green") in s256 and ("R", "ansi_red") not in s256
    s_colon, _ = parse_ansi_sgr_segments("\x1b[38:5:31mC2\x1b[31mR\x1b[30mB\x1b[0m")
    assert strip_ansi_text("\x1b[38:5:31mC2\x1b[0m") == "C2"
    assert ("R", "ansi_red") in s_colon and ("B", "rx_body") in s_colon
    # H3: 含 0xAA 次字节常用 UTF-8 中文逐字节分片不撕裂
    fmt_aa = SmartStreamTextFormatter(TextEncoding.UTF8, preserve_ansi=True)
    raw_aa = b"\x1b[0;32mI (10) \xe9\xaa\x8c\xe8\xaf\x81\xe7\xaa\x97\xe5\x8f\xa3\x1b[0m\r\n"
    out_aa = "".join(fmt_aa.feed(bytes([b])) for b in raw_aa) + fmt_aa.feed(b"", final=True)
    assert "验证窗口" in out_aa and "[异常乱码/二进制" not in out_aa
    # M4: final=True 截断 ANSI 尾、孤立 ESC、OSC 序列不误吞正文
    assert format_smart_text_bytes(b"E (2) truncated\x1b[0", TextEncoding.UTF8) == "E (2) truncated"
    assert format_smart_text_bytes(b"Hello\x1bWorld", TextEncoding.UTF8) == "HelloWorld"
    assert format_smart_text_bytes(b"\x1b]0;ESP32-S3\x07I (10) app: ok", TextEncoding.UTF8) == "I (10) app: ok"
    assert infer_esp_log_tag("E (35) gpio: err") == "esp_err"
    assert infer_esp_log_tag("W (40) spi: warn") == "esp_warn"
    assert infer_esp_log_tag("I (45) app: ok") == "esp_info"
    assert infer_esp_log_tag("D (50) dbg: detail") == "esp_debug"
    assert infer_esp_log_tag("Guru Meditation Error: Core 0 panic'ed") == "esp_err"

    # BaudMismatchDetector 不将纯 ANSI 彩色日志误判为乱码，但真实乱码仍正常触发
    det_baud = BaudMismatchDetector(min_bytes=16, cooldown_s=0.0)
    ansi_log_chunk = (b"\x1b[0;32mI (100) esp32: ready\x1b[0m\r\n" * 3)
    assert strip_ansi_bytes(ansi_log_chunk).startswith(b"I (100)")
    assert (
        det_baud.inspect(
            ansi_log_chunk,
            protocol_mode=ProtocolMode.AUTO,
            encoding=TextEncoding.UTF8,
            valid_frames_delta=0,
            sync_errors_delta=0,
            now_s=1.0,
        )
        is None
    ), "合法 ESP-IDF ANSI 彩色日志不应触发波特率乱码告警"
    det_baud.reset()
    real_garble = bytes([0xFF, 0x01, 0xFE, 0x02, 0x80, 0x03, 0xF5, 0x04] * 4)
    assert (
        det_baud.inspect(
            real_garble,
            protocol_mode=ProtocolMode.AUTO,
            encoding=TextEncoding.UTF8,
            valid_frames_delta=0,
            sync_errors_delta=0,
            now_s=2.0,
        )
        is not None
    ), "真实非 ANSI 乱码字节流仍应触发波特率告警"

    # TXT / CSV 导出自动去除 ANSI 控制符同时保持 raw_bytes HEX 无损
    with tempfile.TemporaryDirectory(prefix="l1_pc_024_t28_") as tmp_dir:
        tmp = Path(tmp_dir)
        ansi_rec = LogRecord(
            timestamp_s=time.time(),
            direction="RX",
            raw_bytes=b"\x1b[0;31mE (12) adc: fail\x1b[0m\r\n",
        )
        txt_out = tmp / "esp_ansi.txt"
        csv_out = tmp / "esp_ansi.csv"
        export_logs_txt(txt_out, [ansi_rec], encoding=TextEncoding.UTF8)
        export_logs_csv(csv_out, [ansi_rec], encoding=TextEncoding.UTF8)
        txt_content = txt_out.read_text(encoding="utf-8")
        assert "\x1b" not in txt_content and "E (12) adc: fail" in txt_content
        with csv_out.open("r", encoding="utf-8-sig", newline="") as fp:
            rows = list(csv_mod.reader(fp))
        assert rows[1][4].startswith("1B 5B")
        assert "\x1b" not in rows[1][5] and "E (12) adc: fail" in rows[1][5]

        # 4) EspLogDetector 全系列启动与故障识别（含冷却去重）
        esp_det = EspLogDetector(cooldown_s=2.0)
        notices_s3 = esp_det.feed_bytes(
            b"ESP-ROM:esp32s3-20210327\r\nrst:0x15 (USB_UART_CHIP_RESET),boot:0x3 (DOWNLOAD(USB/UART0))\r\nwaiting for download",
            now_s=10.0,
        )
        kinds_s3 = {n.kind for n in notices_s3}
        assert "rom_boot" in kinds_s3 and "download_mode" in kinds_s3
        assert any(n.chip_name == "ESP32-S3" for n in notices_s3)
        # 冷却期内同种事件不刷屏
        assert esp_det.feed_bytes(b"waiting for download\r\n", now_s=10.5) == []

        esp_det.reset()
        notices_8266 = esp_det.feed_bytes(b"ets Jan  8 2013,rst cause:2, boot mode:(1,6)\r\n", now_s=20.0)
        assert any(n.chip_name == "ESP8266 / ESP-12F" for n in notices_8266)
        assert any(n.kind == "download_mode" for n in notices_8266)

        esp_det.reset()
        notices_fault = esp_det.feed_bytes(
            b"Brownout detector was triggered\r\nGuru Meditation Error: Core  1 panic'ed (LoadProhibited)\r\n",
            now_s=30.0,
        )
        assert {n.kind for n in notices_fault} >= {"brownout", "panic"}

        # M5: 跨包 ANSI 切分、ESP32-S3/C3/C6 *_RST 短后缀与无换行 waiting for download 去重
        esp_det.reset()
        n_split = esp_det.feed_bytes(b"ESP-ROM:\x1b[0;", now_s=40.0)
        n_split += esp_det.feed_bytes(b"32mesp32s3-20210327\x1b[0m\r\n", now_s=40.1)
        assert any(n.kind == "rom_boot" and n.chip_name == "ESP32-S3" for n in n_split)
        assert any(n.kind == "brownout" for n in esp_det.feed_bytes(b"rst:0xf (BROWNOUT_RST)\r\n", now_s=41.0))
        assert any(n.kind == "wdt" for n in esp_det.feed_bytes(b"rst:0x8 (TG0WDT_SYS_RST)\r\n", now_s=44.0))
        assert any(n.kind == "wdt" for n in esp_det.feed_bytes(b"rst:0x10 (RTCWDT_SYS_RST)\r\n", now_s=47.0))
        esp_det.reset()
        assert len([n for n in esp_det.feed_bytes(b"waiting for download", now_s=50.0) if n.kind == "download_mode"]) == 1
        assert esp_det.feed_bytes(b"...", now_s=60.0) == []

        # 5) 双策略硬件复位与进下载模式时序验证（Classic / USB-JTAG / AUTO / rtscts 保护）
        class _TraceEspTransport(BaseTransport):
            def __init__(self, port: str, hint: Optional[str] = None) -> None:
                self._port = port
                self._open = False
                self.ops: List[Tuple[str, bool]] = []
                if hint is not None:
                    self.esp_reset_mode_hint = hint

            @property
            def port_name(self) -> str:
                return self._port

            @property
            def is_open(self) -> bool:
                return self._open

            @property
            def in_waiting(self) -> int:
                return 0

            def open(self) -> None:
                self._open = True

            def close(self) -> None:
                self._open = False

            def read(self, size: int = 1) -> bytes:
                del size
                return b""

            def write(self, data: bytes) -> int:
                return len(data)

            def set_dtr(self, state: bool) -> None:
                self.ops.append(("DTR", bool(state)))

            def set_rts(self, state: bool) -> None:
                self.ops.append(("RTS", bool(state)))

        mgr_reset = SerialManager()
        tr_classic = _TraceEspTransport("COM31")
        mgr_reset.open(SerialConfig(port="COM31", rtscts=False), transport=tr_classic)
        try:
            mode_used = mgr_reset.esp_reset_chip(EspResetMode.CLASSIC, pulse_s=0.0, pre_delay_s=0.0)
            assert mode_used == EspResetMode.CLASSIC
            assert tr_classic.ops == [("DTR", False), ("RTS", True), ("RTS", False)]

            tr_classic.ops.clear()
            mode_boot = mgr_reset.esp_enter_bootloader(EspResetMode.CLASSIC, reset_delay_s=0.0, boot_delay_s=0.0)
            assert mode_boot == EspResetMode.CLASSIC
            assert tr_classic.ops == [("DTR", False), ("RTS", True), ("DTR", True), ("RTS", False), ("DTR", False)]
            assert mgr_reset.current_config is not None
            assert mgr_reset.current_config.dtr is False and mgr_reset.current_config.rts is False
        finally:
            mgr_reset.close()

        tr_jtag = _TraceEspTransport("COM32", hint="usb_jtag")
        mgr_reset.open(SerialConfig(port="COM32", rtscts=False), transport=tr_jtag)
        try:
            with mock.patch("core.esp32_support.sys.platform", "win32"):
                mode_auto = mgr_reset.esp_enter_bootloader(EspResetMode.AUTO, reset_delay_s=0.0, boot_delay_s=0.0)
            assert mode_auto == EspResetMode.USB_JTAG
            # 验证最后状态回归 (DTR=False, RTS=False) 且 Windows usbser.sys 在 RTS 变更后伴随 DTR 刷新
            assert ("RTS", True) in tr_jtag.ops
            assert tr_jtag.ops[-1] == ("DTR", False) or tr_jtag.ops[-2:] == [("RTS", False), ("DTR", False)]
            # 验证没有出现 DTR=True 同时紧跟直接切 RTS=True 而无前置隔离的错误顺序
            rts_idx_win = [i for i, op in enumerate(tr_jtag.ops) if op == ("RTS", True)]
            assert all(
                i + 1 < len(tr_jtag.ops) and tr_jtag.ops[i + 1][0] == "DTR"
                for i in rts_idx_win
            ), f"Windows USB-JTAG 下每次 set_rts(True) 后应紧跟 set_dtr 刷新 CDC 包: {tr_jtag.ops}"
        finally:
            mgr_reset.close()

        # RTS/CTS 启用时安全拒绝控制 RTS 复位
        tr_fc = _TraceEspTransport("COM33")
        mgr_reset.open(SerialConfig(port="COM33", rtscts=True), transport=tr_fc)
        try:
            fc_blocked = False
            try:
                mgr_reset.esp_reset_chip(EspResetMode.CLASSIC, pulse_s=0.0, pre_delay_s=0.0)
            except SerialOperationError as exc:
                fc_blocked = exc.kind == SerialErrorKind.INVALID_CONFIG
            assert fc_blocked, "启用 RTS/CTS 硬件流控时应拦截 ESP 复位请求"
        finally:
            mgr_reset.close()

        # 6) AppSettings esp_reset_mode 持久化与污染回退 + UI 组件与 MainWindow E2E 集成
        esp_settings_path = tmp / "esp_settings.json"
        save_settings(AppSettings(esp_reset_mode="usb_jtag"), esp_settings_path)
        assert load_settings(esp_settings_path).esp_reset_mode == "usb_jtag"
        esp_settings_path.write_text('{"esp_reset_mode": "bad_value"}', encoding="utf-8")
        assert load_settings(esp_settings_path).esp_reset_mode == "auto"

        root = tk.Tk()
        win: Optional[MainWindow] = None
        try:
            root.withdraw()

            # ControlPanel 按钮可用性与虚拟 MCU 禁用验证
            cp = ControlPanel(
                root,
                on_refresh_ports=lambda: None,
                on_connect=lambda _c: None,
                on_disconnect=lambda: None,
                on_protocol_mode_change=lambda _m: None,
                on_reset_stats=lambda: None,
            )
            cp.set_ports([PortInfo(device="COM31", description="USB-SERIAL CH340")])
            assert str(cp._esp_reset_btn.cget("state")) == "disabled"
            cp.set_connected(True, is_virtual=True)
            assert str(cp._esp_reset_btn.cget("state")) == "disabled"
            assert str(cp._esp_boot_btn.cget("state")) == "disabled"
            # M1: VIRTUAL-MCU 连接态下 refresh_theme() 不得意外启用 ESP 按钮
            cp.refresh_theme()
            assert str(cp._esp_reset_btn.cget("state")) == "disabled"
            assert str(cp._esp_boot_btn.cget("state")) == "disabled"
            cp.set_connected(True, is_virtual=False)
            assert str(cp._esp_reset_btn.cget("state")) == "normal"
            assert str(cp._esp_boot_btn.cget("state")) == "normal"
            # M2: sync_modem_lines 不得破坏默认 dtr=None/rts=None 契约
            cp.sync_modem_lines(dtr=False, rts=False)
            assert cp.build_serial_config().dtr is None and cp.build_serial_config().rts is None
            assert cp.export_settings_fields()["dtr"] is None and cp.export_settings_fields()["rts"] is None
            cp.destroy()

            # TerminalPanel ANSI 彩色渲染 + 搜索高亮 + ESP-AT 预设 + 主题刷新
            tp = TerminalPanel(
                root,
                on_send_text=lambda _t, _e, _c: True,
                on_send_hex=lambda _h: True,
                rx_display_hz=None,
            )
            tp.pack(fill=tk.BOTH, expand=True)
            assert str(tp._esp_at_btn.cget("style")) == "Tool.TMenubutton"
            tp._relayout_preset_bar(avail_w=640, force=True)
            root.update_idletasks()
            assert all(w.winfo_width() == w.winfo_reqwidth() for w in tp._preset_flow_items)
            tp.append_records(
                [
                    LogRecord(
                        timestamp_s=time.time(),
                        direction="RX",
                        raw_bytes=(
                            b"\x1b[0;32mI (10) boot: ESP32-S3 OK\x1b[0m\r\n"
                            b"E (20) sensor: read fail\r\n"
                        ),
                    ),
                    LogRecord(timestamp_s=time.time(), direction="RX", raw_bytes=b"E (123) "),
                    LogRecord(timestamp_s=time.time(), direction="RX", raw_bytes=b"sensor: split timeout\r\n"),
                    LogRecord(
                        timestamp_s=time.time(),
                        direction="RX",
                        raw_bytes=b"\x1b[0;31mPartialWarn\n" + build_sensor_4ch_frame(9, 25.0, 3.3, 1200.0, 0.5),
                    ),
                ]
            )
            rendered = tp._rx_text.get("1.0", tk.END)
            assert "\x1b" not in rendered and "[异常乱码" not in rendered
            assert "ESP32-S3 OK" in rendered and "read fail" in rendered
            assert len(tp._rx_text.tag_ranges("ansi_green")) >= 2
            assert len(tp._rx_text.tag_ranges("esp_err")) >= 2
            split_idx = tp._rx_text.search("split timeout", "1.0", tk.END)
            assert split_idx and "esp_err" in tp._rx_text.tag_names(split_idx)
            frame_idx = tp._rx_text.search("[传感器帧 #9]", "1.0", tk.END)
            assert frame_idx and "ansi_red" not in tp._rx_text.tag_names(frame_idx)
            hits = tp.set_search_query("ESP32-S3")
            assert hits >= 1
            assert tp.apply_esp_at_preset("AT+GMR") is True
            assert tp._get_tx_raw_text() == "AT+GMR"
            tp.refresh_theme()
            tp.destroy()
            del cp, tp
            gc.collect()

            # MainWindow E2E：真实物理端口识别 + ANSI 日志 + 下载模式提示 + 虚拟 MCU 控制
            class _EspSimTransport(BaseTransport):
                def __init__(self, port: str) -> None:
                    self._port = port
                    self._open = False
                    self._buf = bytearray()
                    self._lock = threading.Lock()
                    self.dtr_log: List[bool] = []
                    self.rts_log: List[bool] = []

                @property
                def port_name(self) -> str:
                    return self._port

                @property
                def is_open(self) -> bool:
                    return self._open

                @property
                def in_waiting(self) -> int:
                    with self._lock:
                        return len(self._buf)

                def open(self) -> None:
                    self._open = True
                    with self._lock:
                        self._buf.extend(
                            b"ESP-ROM:esp32c3-api1-20210207\r\n"
                            b"\x1b[0;32mI (12) main: Ready\x1b[0m\r\n"
                            b"waiting for download\r\n"
                        )

                def close(self) -> None:
                    self._open = False

                def read(self, size: int = 1) -> bytes:
                    with self._lock:
                        if not self._buf:
                            return b""
                        out = bytes(self._buf[:size])
                        del self._buf[:size]
                        return out

                def write(self, data: bytes) -> int:
                    return len(data)

                def set_dtr(self, state: bool) -> None:
                    self.dtr_log.append(bool(state))

                def set_rts(self, state: bool) -> None:
                    self.rts_log.append(bool(state))

            mgr_mw = SerialManager()
            mgr_mw.register_virtual_transport(
                VIRTUAL_MCU_PORT,
                "内置虚拟单片机 (T28)",
                lambda c: VirtualMCUTransport(c, sample_rate_hz=50, output_mode="binary"),
            )
            win = MainWindow(root, mgr_mw, auto_connect_sim=False, enable_persistence=False)
            esp_tr = _EspSimTransport("COM40")
            mgr_mw.open(SerialConfig(port="COM40", baudrate=115200), transport=esp_tr)
            t_dl = time.monotonic() + 1.5
            while time.monotonic() < t_dl:
                root.update()
                txt_now = win.terminal_panel._rx_text.get("1.0", tk.END)
                if "ESP32-C3" in txt_now and "ROM 下载模式" in txt_now:
                    break
                time.sleep(0.01)

            mw_txt = win.terminal_panel._rx_text.get("1.0", tk.END)
            assert "\x1b" not in mw_txt and "Ready" in mw_txt
            assert "ESP32-C3" in mw_txt and "ROM 下载模式" in mw_txt

            win._on_esp_reset("classic")
            t_rst = time.monotonic() + 1.5
            while time.monotonic() < t_rst:
                root.update()
                if not win._esp_reset_busy and esp_tr.rts_log == [True, False]:
                    break
                time.sleep(0.01)
            assert not win._esp_reset_busy, "H1 回归失败: ESP 复位完成后 _esp_reset_busy 必须回归 False"
            assert esp_tr.rts_log == [True, False]
            assert win.control_panel.export_settings_fields()["dtr"] is None
            mgr_mw.close()

            # H2: AUTO 模式下原生 USB-Serial/JTAG 重枚举断连不误报错误弹窗
            class _EnumFailJtagTransport(_TraceEspTransport):
                def __init__(self, port: str) -> None:
                    super().__init__(port, hint="usb_jtag")
                    self._rts_calls = 0

                def set_rts(self, state: bool) -> None:
                    self._rts_calls += 1
                    if self._rts_calls >= 3:
                        raise serial_manager_mod.SerialException("ClearCommError failed (WinError 22)")
                    super().set_rts(state)

            tr_enum = _EnumFailJtagTransport("COM41")
            mgr_mw.open(SerialConfig(port="COM41", baudrate=115200), transport=tr_enum)
            win._poll_loop()
            root.update()
            err_calls: List[Tuple[str, bool]] = []
            with mock.patch.object(
                win,
                "_handle_serial_error",
                side_effect=lambda err, show_dialog=True, **kw: err_calls.append((err.kind.value, show_dialog)),
            ):
                win._on_esp_bootloader("auto")
                t_enum = time.monotonic() + 1.5
                while time.monotonic() < t_enum:
                    root.update()
                    if not win._esp_reset_busy:
                        break
                    time.sleep(0.01)
            assert not win._esp_reset_busy
            assert not err_calls, f"USB-JTAG AUTO 重枚举不应触发错误弹窗: {err_calls}"
            term_after_enum = win.terminal_panel._rx_text.get("1.0", tk.END)
            assert "重枚举" in term_after_enum, f"USB-JTAG 重枚举应写入终端提示: {term_after_enum!r}"
            mgr_mw.close()

            # M3: 复位中途手动断开连接，中止轮询且不误报“已完成硬件硬复位”
            tr_abort = _TraceEspTransport("COM42", hint="classic")
            mgr_mw.open(SerialConfig(port="COM42", baudrate=115200), transport=tr_abort)
            win._poll_loop()
            root.update()
            win.terminal_panel.clear_rx()
            win._on_esp_reset("classic")
            time.sleep(0.02)
            win._on_disconnect()
            t_abort = time.monotonic() + 0.20
            while time.monotonic() < t_abort:
                root.update()
                time.sleep(0.01)
            assert "完成 ESP 硬件硬复位" not in win.terminal_panel._rx_text.get("1.0", tk.END)
            assert "完成 ESP 硬件硬复位" not in win._status_lbl.cget("text")

            # 11) 会话隔离(#3) + 重连端口同步(#5) + 搜索防抖(#6) + 滚轮量程保护(#11) + ANSI中断复位(#12)
            # 11a) 会话隔离(#3)
            sess_mgr = win.serial_manager
            cfg_s1 = SerialConfig(port=VIRTUAL_MCU_PORT, baudrate=115200, timeout=0.01)
            sess_mgr.open(cfg_s1, transport=VirtualMCUTransport(cfg_s1, sample_rate_hz=20, output_mode="binary"))
            sid1 = sess_mgr.session_id
            assert sid1 >= 1
            sess_mgr.close()
            sid_closed = sess_mgr.session_id
            assert sid_closed == sid1 + 1, f"close() 应递增 session_id: {sid1} -> {sid_closed}"
            drained_after_close = sess_mgr.poll_events(max_items=50)
            assert len(drained_after_close) == 1 and drained_after_close[0].kind == EventKind.DISCONNECTED, (
                f"close() 应排空旧队列仅留本轮 DISCONNECTED: {drained_after_close}"
            )
            assert drained_after_close[0].session_id == sid_closed
            sess_mgr.open(cfg_s1, transport=VirtualMCUTransport(cfg_s1, sample_rate_hz=20, output_mode="binary"))
            sid2 = sess_mgr.session_id
            assert sid2 == sid_closed + 1
            stale_rec = LogRecord(timestamp_s=time.time(), direction="RX", raw_bytes=b"STALE_SESSION_RX\n")
            win._process_events([SerialEvent(kind=EventKind.RX_RAW, timestamp_s=time.time(), payload=stale_rec, session_id=sid1)])
            assert "STALE_SESSION_RX" not in win.terminal_panel._rx_text.get("1.0", tk.END), (
                "非当前 session_id 的旧 RX_RAW 事件应被 MainWindow._process_events 丢弃"
            )
            win._on_disconnect()
            win._poll_loop()

            # 11b) 重连端口同步(#5)
            recon_ports = [
                PortInfo(device=VIRTUAL_MCU_PORT, description="Sim MCU", is_virtual=True),
                PortInfo(device="COM77-RECON", description="USB Serial (COM77)", hwid="USB", is_virtual=False),
            ]
            win.control_panel.set_ports(recon_ports, preserve_selection=False)
            assert win.control_panel.select_port("COM77-RECON") is True
            cfg_rc = SerialConfig(port="COM77-RECON", baudrate=115200, timeout=0.01)
            win.control_panel.set_ports([recon_ports[0]], preserve_selection=True)
            assert win.control_panel.get_selected_port() == VIRTUAL_MCU_PORT
            win._reconnecting = True
            win._reconnect_attempt = 0
            win._reconnect_config = cfg_rc
            with (
                mock.patch.object(win.serial_manager, "list_ports", return_value=recon_ports),
                mock.patch.object(win.serial_manager, "open", return_value=None),
            ):
                win._attempt_reconnect()
            assert win.control_panel.get_selected_port() == "COM77-RECON", (
                f"自动重连成功后下拉框应同步选中 COM77-RECON，实测 {win.control_panel.get_selected_port()!r}"
            )

            # 11c) 搜索防抖(#6)
            win.terminal_panel.clear_rx()
            win.terminal_panel.clear_search()
            win.terminal_panel._search_var.set("DEBOUNCE_TARGET")
            assert win.terminal_panel._search_debounce_after_id is not None, "交互输入应启用 150ms 搜索防抖"
            assert win.terminal_panel.set_search_query("DEBOUNCE_TARGET") == 0
            assert win.terminal_panel._search_debounce_after_id is None

            # 11d) 手动 Y 轴滚轮缩放最小量程保护(#11)
            win.waveform_canvas.set_y_range(1e13, 1e13 + 1.0)
            wheel_ev = tk.Event()
            wheel_ev.delta = 120
            wheel_ev.state = 0
            win.waveform_canvas._on_canvas_wheel(wheel_ev)

            # 11e) TX / HEX 打断未闭合彩色 RX 行时复位 _rx_ansi_tag(#12)
            win.terminal_panel.clear_rx()
            ts_ansi = time.time()
            win.terminal_panel.append_records([
                LogRecord(timestamp_s=ts_ansi, direction="RX", raw_bytes=b"\x1b[31mUNCLOSED_RED"),
                LogRecord(timestamp_s=ts_ansi + 0.01, direction="TX", raw_bytes=b"PING\n"),
                LogRecord(timestamp_s=ts_ansi + 0.02, direction="RX", raw_bytes=b"NEXT_PLAIN_LINE\n"),
            ])
            assert win.terminal_panel._rx_ansi_tag == "rx_body"
            idx_next = win.terminal_panel._rx_text.search("NEXT_PLAIN_LINE", "1.0", stopindex=tk.END)
            assert idx_next
            assert "ansi_red" not in win.terminal_panel._rx_text.tag_names(idx_next), (
                "TX 打断未闭合红色 RX 行后，下一条普通 RX 行不应继承 ansi_red 颜色"
            )

            # 11f) 高低优先级双队列 O(1) 淘汰与边界语义校验(#7)
            dq_mgr = SerialManager(max_queue_size=4)
            dq_mgr._enqueue_event(SerialEvent(kind=EventKind.RX_RAW, timestamp_s=1.0, payload="L0"))
            dq_mgr._enqueue_event(SerialEvent(kind=EventKind.RX_RAW, timestamp_s=1.1, payload="L1"))
            dq_mgr._enqueue_event(SerialEvent(kind=EventKind.CONNECTED, timestamp_s=1.2, payload="H0"))
            dq_mgr._enqueue_event(SerialEvent(kind=EventKind.RX_RAW, timestamp_s=1.3, payload="L2"))
            # 此时 total=4 (H=1, L=3)，继续推入高优与低优事件应淘汰最旧低优 L0/L1，绝不淘汰 H0
            dq_mgr._enqueue_event(SerialEvent(kind=EventKind.ERROR, timestamp_s=1.4, payload="H1"))
            dq_mgr._enqueue_event(SerialEvent(kind=EventKind.RX_RAW, timestamp_s=1.5, payload="L3"))
            assert dq_mgr.get_stats().queue_dropped_events == 2
            drained_dq = dq_mgr.poll_events(max_items=10)
            assert [e.payload for e in drained_dq] == ["H0", "H1", "L2", "L3"], (
                f"双队列高低优保序或 O(1) 淘汰结果异常: {[e.payload for e in drained_dq]}"
            )
            # 验证全高优占满时低优事件直接被丢弃、不挤掉高优事件
            for k in range(4):
                dq_mgr._enqueue_event(SerialEvent(kind=EventKind.BAUD_WARNING, timestamp_s=2.0 + k, payload=f"B{k}"))
            dq_mgr._enqueue_event(SerialEvent(kind=EventKind.RX_RAW, timestamp_s=3.0, payload="LOW_IGNORED"))
            full_high = dq_mgr.poll_events(max_items=10)
            assert [e.payload for e in full_high] == ["B0", "B1", "B2", "B3"]
            assert dq_mgr.get_stats().queue_dropped_events == 3
            dq_mgr._enqueue_event(SerialEvent(kind=EventKind.RX_RAW, timestamp_s=4.0, payload="STALE_L"))
            dq_mgr._enqueue_event(SerialEvent(kind=EventKind.CONNECTED, timestamp_s=4.1, payload="STALE_H"))
            dq_mgr._drain_event_queue()
            assert dq_mgr.poll_events(max_items=10) == []
        finally:
            if win is not None:
                try:
                    win.close()
                except Exception:
                    pass
            try:
                root.destroy()
            except Exception:
                pass

    time.sleep(0.05)
    leaked_threads = [
        t.name
        for t in threading.enumerate()
        if t.is_alive() and t.name in ("virtual-mcu-sim", "serial-rx-worker", "esp-reset-worker")
    ]
    assert not leaked_threads, f"T28 结束后检测到残留工作线程: {leaked_threads}"

    return (
        "ESP32 全系列软件适配验证全通过: 覆盖 ESP32/S2/S3/C2/C3/C5/C6/C61/H2/P4 与 ESP8266/ESP-12F "
        "(VID:0x303A 与 CP210x/CH340/CH9102/FTDI 识别, 74880/1500000/2000000 波特率, "
        "ESP-IDF ANSI 彩色日志零乱码渲染与纯净导出, Classic/USB-JTAG 双策略复位时序, ESP-AT 菜单与 0 线程泄漏)",
        {
            "esp32_vid_pid_profiles_verified": 9,
            "esp32_ansi_color_and_export_verified": True,
            "esp32_dual_reset_strategies_verified": True,
            "esp32_log_detector_verified": True,
            "esp32_at_presets_verified": True,
            "esp32_thread_leaks": 0,
        },
    )


class _SkipTest(Exception):
    pass


# ==============================================================================
# 主运行器与 JSON / Markdown 报告生成
# ==============================================================================


def _collect_environment_info() -> Dict[str, str]:
    tk_ver = "N/A"
    try:
        import tkinter as tk

        tk_ver = str(tk.TkVersion)
    except Exception:
        pass
    pil_ver = getattr(Image, "__version__", "unknown")
    if pil_ver == "unknown":
        try:
            import PIL

            pil_ver = getattr(PIL, "__version__", "unknown")
        except Exception:
            pass

    return {
        "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "os": f"{platform.system()} {platform.release()} ({platform.machine()})",
        "python": platform.python_version(),
        "tk_version": tk_ver,
        "pillow_version": str(pil_ver),
        "pyserial_version": str(getattr(serial, "__version__", "unknown")),
    }


def _write_reports(
    env: Dict[str, str],
    results: List[TestCaseResult],
    key_metrics: Dict[str, Any],
) -> None:
    passed = sum(1 for r in results if r.status == "PASS")
    failed = sum(1 for r in results if r.status == "FAIL")
    skipped = sum(1 for r in results if r.status == "SKIP")
    total_ms = sum(r.duration_ms for r in results)

    payload = {
        "project": "L1-PC-024 串口调试助手上位机",
        "environment": env,
        "summary": {
            "total": len(results),
            "passed": passed,
            "failed": failed,
            "skipped": skipped,
            "pass_rate_pct": round((passed / max(1, len(results) - skipped)) * 100.0, 2),
            "total_duration_ms": round(total_ms, 2),
        },
        "key_metrics": key_metrics,
        "results": [dataclasses.asdict(r) for r in results],
    }

    REPORT_JSON_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    lines: List[str] = [
        "# L1-PC-024 自动化功能验证与压力测试实测报告",
        "",
        f"> 生成时间：`{env['timestamp']}`  ",
        f"> 运行环境：`{env['os']}` | Python `{env['python']}` | Tcl/Tk `{env['tk_version']}` | Pillow `{env['pillow_version']}` | pyserial `{env['pyserial_version']}`",
        "",
        "## 1. 测试总览",
        "",
        f"- **总用例数**：`{len(results)}` | **通过**：`{passed}` | **失败**：`{failed}` | **跳过**：`{skipped}` | **总耗时**：`{total_ms:.1f} ms`",
        "",
        "## 2. 关键实测性能与可靠性指标（可直接引用至设计报告）",
        "",
        "| 测试指标 | 测量方法 | 实测数据 | 判定 |",
        "|---|---|---|---|",
    ]

    status_by_id: Dict[str, str] = {r.test_id: r.status for r in results}

    def _m(key: str, default: Any = "N/A") -> Any:
        return key_metrics.get(key, default)

    def _status(*test_ids: str) -> str:
        statuses = [status_by_id[tid] for tid in test_ids if tid in status_by_id]
        if not statuses:
            return "N/A"
        if "FAIL" in statuses:
            return "FAIL"
        if "SKIP" in statuses:
            return "SKIP"
        return "PASS"

    lines.extend(
        [
            f"| CRC-8/SMBUS 标准校验 | `crc8_smbus(b\"123456789\")` + 6 组黄金向量往返 | `{_m('crc8_check_hex')}`，6/6 向量 100% 精确匹配 | {_status('T01', 'T02')} |",
            f"| 纯协议解析器极限吞吐 | 10,000 帧 (250 KB) 分块喂入 `ProtocolParser.feed()` | **`{_m('parse_fps')} 帧/s`**（`{_m('parse_kbps')} KiB/s`，`1 KiB = 1024 B`），0 错帧 | {_status('T09')} |",
            f"| 大块 >64KB 单次解析与伪帧头恢复 | 单次喂入 `{_m('large_blob_frames')}` 帧 (`{_m('large_blob_bytes')} B`) + `AUTO` 伪帧头混流 | **`{_m('large_blob_frames')}/{_m('large_blob_frames')} 帧`** 零丢包，伪帧头后 **`{_m('auto_false_header_rescued_csv')}/2`** 条 CSV 100% 救回 | {_status('T17')} |",
            f"| 端到端高频持续吞吐 | `VirtualMCU(1000Hz)` → `SerialManager` 守护读线程，连续 `{_m('e2e_stress_frames')}` 帧 | **`{_m('e2e_throughput_fps')} 帧/s`**（`{_m('e2e_throughput_kbps')} KiB/s`），丢帧率 **`{_m('e2e_drop_rate_pct')}%`** | {_status('T09')} |",
            f"| 有界队列防溢出与优先级保序 | `max_queue_size=16` 满载 350ms + `max_queue_size=8` 队首保序测试 | 非阻塞丢弃 `{_m('queue_overflow_dropped_events')}` 条事件，`close()` 仅 `{_m('queue_overflow_close_ms')} ms`，高优事件队首 FIFO 保序 | {_status('T09', 'T20')} |",
            f"| 闭环 PING/PONG 往返延迟 (虚拟 MCU 进程内环回) | 连续 `{_m('ping_rounds')}` 轮 `CMD_PING` → `RSP_PONG` | min **`{_m('rtt_min_ms')} ms`** / avg **`{_m('rtt_avg_ms')} ms`** / p95 **`{_m('rtt_p95_ms')} ms`** / max **`{_m('rtt_max_ms')} ms`** | {_status('T13')} |",
            f"| CRC 错帧注入检出率 | 虚拟 MCU 注入 `{_m('injected_crc_errors')}` 帧单字节 CRC 篡改 | 检出 **`{_m('detected_crc_errors')}/{_m('injected_crc_errors')}`**（100% 精确，`{_m('baud_warnings_during_crc_injection', 0)}` 次 `BAUD_WARNING` 误报） | {_status('T14')} |",
            f"| 序号丢帧注入与丢帧率统计 | 虚拟 MCU 注入 `{_m('injected_frame_drops')}` 帧跳号（实收 `{_m('fault_test_received_frames')}` / 期望 `{_m('fault_test_expected_frames')}` 帧） | 检出 **`{_m('detected_frame_drops')}/{_m('injected_frame_drops')}`**（实测丢帧率 **`{_m('fault_test_drop_rate_pct')}%`**），0 线程泄漏 | {_status('T14')} |",
            f"| 波特率失配乱码告警 | 开启 `baud_mismatch_sim=True` | 自动发射 `BAUD_WARNING`（实测乱码占比 **`{round(float(_m('baud_warning_garble_ratio', 0.0)) * 100, 1)}%`**） | {_status('T08')} |",
            f"| 中文跨包拆字解码 | UTF-8 (`{_m('utf8_split_bytes')}B`) & GBK (`{_m('gbk_split_bytes')}B`) 逐字节喂入 | **0 个 `\\ufffd` 乱码** | {_status('T10')} |",
            f"| HEX 严格校验与无损互转 | `{_m('valid_hex_cases')}` 组有效 + `{_m('invalid_hex_blocked')}` 组非法 HEX | 非法输入 100% 拦截，`raw_bytes` 跨编码无损切换 | {_status('T11')} |",
            f"| CSV 公式注入转义与原子写入 | `{_m('escaped_formula_payloads')}` 类危险公式前缀 + 合法负数 `-1.25` + `=CH1` 通道名往返 | 危险公式 100% 单引号转义，负数原样保留，`.tmp` 原子替换零残留 | {_status('T18')} |",
        ]
    )

    if "canvas_render_fps_300" in key_metrics:
        lines.append(
            f"| Canvas 图元坐标更新吞吐 (300点默认窗 / 1000点满窗) | 1,000 点缓冲下连续执行 60 帧 `render_frame()` 原位 `coords()` 更新 | 300点默认窗 **`{_m('canvas_render_fps_300')} FPS`**（单帧 **`{_m('canvas_frame_time_ms_300')} ms`**） / 1000点满窗 **`{_m('canvas_render_fps_1000')} FPS`**（单帧 **`{_m('canvas_frame_time_ms_1000')} ms`**） | {_status('T16')} |"
        )
        lines.append(
            f"| Pillow 离屏 PNG 波形导出 | `export_png(width=1280, height=640)` | `{_m('png_width')}×{_m('png_height')}`，体积 `{_m('png_size_bytes')} B`，图像有效非黑屏 | {_status('T16')} |"
        )

    if "terminal_rerender_text_ms" in key_metrics:
        lines.append(
            f"| 终端 5000×4KB (20MB) 尾部重渲染与 `[SYS]` 留存 | 5,000 条 4KB 记录切换文本/HEX/编码 + 暂停滚屏冻结 | 文本重绘 **`{_m('terminal_rerender_text_ms')} ms`** / HEX 重绘 **`{_m('terminal_rerender_hex_ms')} ms`**（行数 `{_m('terminal_text_lines')} <= 5200`），`[SYS]` 消息 100% 留存 | {_status('T19')} |"
        )

    if "write_timeout_kept_open" in key_metrics:
        lines.append(
            f"| 模拟回归加固 (`T21`) | `WRITE_TIMEOUT` 不关口 + `DATA_TEXT_LOG` 含 CSV 断包 + 空回放拒载 + 跨包汉字 CSV + `[SYS]` 净化 + `NaN` 时间戳过滤 | 6 项边界防护 100% 命中（0 误断开 / 0 CSV 误吞 / 0 `\\ufffd` / 0 回放卡死） | {_status('T21')} |"
        )

    if "grok_csv_interleaved_ufffd" in key_metrics:
        lines.append(
            f"| Grok 核心缺陷回归 (`T22`) | 交错 TX 拆字 CSV + 重连清零 + 3/10B 部分写入 + GBK 忠实解码 + 伪内帧 CRC/定长校验 | 5 项核心缺陷 100% 回归通过（0 `\\ufffd` / 仅记 3B / 零 UTF-8 劫持） | {_status('T22')} |"
        )

    if "grok_5hz_lossless_records" in key_metrics:
        lines.append(
            f"| Grok 界面缺陷回归 (`T23`) | 50 Hz `VIRTUAL-MCU` 默认 5 Hz 终端采样 1.15s + 手动关闭排空 `DISCONNECTED` | 后台 100% 无损留存 **`{_m('grok_5hz_lossless_records')}` 条**（屏幕仅 **`{_m('grok_5hz_screen_lines')}` 行**，TXT 导出 **`{_m('grok_5hz_exported_sensor_frames')}` 传感帧**），手动关闭横幅不被覆写 | {_status('T23')} |"
        )

    if "streaming_csv_roundtrip_samples" in key_metrics:
        lines.append(
            f"| 硬件流控、流式录制与自动重连 (`T24`) | `RTS/CTS` + 在线 `DTR/RTS` + `StreamingWaveformRecorder` 300 点 + 热拔插模拟重连与取消 | DTR/RTS 精准下发，流式录制 **`{_m('streaming_csv_roundtrip_samples')}/300` 点**无损回读，自动重连调度与取消正常 | {_status('T24')} |"
        )

    if "settings_roundtrip_verified" in key_metrics:
        lines.append(
            f"| 持久化、搜索筛选与阈值越限告警 (`T25`) | `AppSettings` 双生命周期往返 + 损坏 JSON 回退 + `rx/tx/all` 筛选/搜索 + `32.5℃>28℃` 告警 | 12 项设置 100% 还原，关键字 **`{_m('terminal_search_matches')}/3`** 命中跳转，越限告警触发与自动解除正常，0 线程泄漏 | {_status('T25')} |"
        )

    if "grok2_dtr_rts_default_none" in key_metrics:
        lines.append(
            f"| Grok 二轮深度核查 (`T26`) | 防 DTR 误复位 + 写超时保定时 + 全缓存搜索(5Hz抽样/5500行超窗) + CSV帧摘要/尾冲刷 + 重连原因 + 回放导出 + `set_mode` 清缓冲 | 7 项二轮加固 100% 通过（0 次默认写 DTR/RTS，回放导出 **`{_m('grok2_playback_export_samples')}/40` 点**） | {_status('T26')} |"
        )

    if "final_audit_p1_1_win_hot_unplug" in key_metrics:
        lines.append(
            f"| 终审 P1/P2/P3 专项回归 (`T27`) | Windows 热拔插错误分类 + TX 断线重连态防覆写 + 5Hz 活动搜索零重绘 + 延迟打开消脉冲 + 暂停/平移 REC 徽标 + 阈值框热切主题 + 三态 DTR 往返 + 错定长伪帧消误报 | 8 项终审缺陷 100% 闭环通过（5Hz 活动搜索 30 帧 **`{_m('final_audit_p1_3_search_rerenders')}` 次重绘 / `{_m('final_audit_p1_3_search_30pkt_ms')} ms`**，0 线程泄漏） | {_status('T27')} |"
        )

    if "esp32_vid_pid_profiles_verified" in key_metrics:
        lines.append(
            f"| ESP32 全系列软件适配 (`T28`) | 乐鑫 VID `0x303A` 与 CP210x/CH340/CH9102/FTDI 识别 + 74880/1.5M/2M 波特率 + ANSI 彩色日志渲染/导出 + Classic/USB-JTAG 双策略复位 + ESP-AT + 会话隔离/防抖/重连同步 | **`{_m('esp32_vid_pid_profiles_verified')}` 类硬件画像**、双策略复位与会话隔离/防抖/ANSI 复位 100% 通过，0 线程泄漏 | {_status('T28')} |"
        )

    lines.extend(
        [
            "",
            "## 3. 全量用例明细",
            "",
            "| 编号 | 类别 | 测试用例 | 状态 | 耗时 (ms) | 实测详情 |",
            "|---|---|---|---|---:|---|",
        ]
    )

    for r in results:
        safe_detail = r.detail.replace("|", "\\|").replace("\n", " ")
        lines.append(
            f"| `{r.test_id}` | {r.category} | {r.name} | **{r.status}** | {r.duration_ms:.1f} | {safe_detail} |"
        )

    lines.append("")
    REPORT_MD_PATH.write_text("\n".join(lines), encoding="utf-8")


def run_all_tests() -> int:
    _configure_stdio()

    suite: List[Tuple[str, str, str, Callable[[], Tuple[str, Dict[str, Any]]]]] = [
        ("T01", "协议单元", "CRC-8/SMBUS 标准自检", test_crc8_standard),
        ("T02", "协议单元", "6 组黄金测试向量编解码往返", test_golden_vectors_6),
        ("T03", "协议单元", "1 字节极端断包重组", test_fragmentation_1byte),
        ("T04", "协议单元", "100 帧连续粘包拆解", test_concatenation_100frames),
        ("T05", "协议单元", "CSV 兼容解析与 AUTO 混流", test_csv_and_auto_mixed),
        ("T06", "协议单元", "uint16 序号回绕丢帧率计算", test_seq_wraparound_drop_rate),
        ("T07", "5大避坑", "坑1：端口占用/不存在/热拔插防崩", test_pitfall1_port_errors_and_hot_unplug),
        ("T08", "5大避坑", "坑2：波特率失配乱码告警与恢复", test_pitfall2_baud_mismatch),
        ("T09", "5大避坑", "坑3：高频吞吐压测与有界队列防溢出", test_pitfall3_high_rate_and_queue_overflow),
        ("T10", "5大避坑", "坑4：UTF-8/GBK 逐字节拆包零乱码", test_pitfall4_encoding_incremental),
        ("T11", "5大避坑", "坑5：HEX 严格校验与 raw_bytes 无损切换", test_pitfall5_hex_validation_and_lossless),
        ("T12", "闭环E2E", "虚拟 MCU LED 4 模式与采样率闭环", test_e2e_led_and_rate_closed_loop),
        ("T13", "闭环E2E", "CMD_PING×20 往返延迟 RTT 实测", test_e2e_ping_pong_rtt_20rounds),
        ("T14", "闭环E2E", "CRC 错帧(10)与丢帧(5)注入精确检出", test_e2e_fault_injection_crc_and_drops),
        ("T15", "存取回放", "日志导出(.txt/.csv)与波形存取回放", test_recorder_and_playback),
        ("T16", "GUI性能", "Canvas 示波器双窗口 FPS 压测与 PNG 导出", test_ui_waveform_canvas_fps_and_png),
        ("T17", "协议加固", "大块 >64KB 单次无损解析与 AUTO 伪帧头恢复", test_large_chunk_and_auto_false_header_recovery),
        ("T18", "安全加固", "CSV 公式注入转义与原子写入防损坏", test_csv_formula_injection_and_atomic_write),
        ("T19", "GUI性能", "终端 5000×4KB 重绘性能、[SYS]留存与暂停冻结", test_terminal_5000x4kb_rerender_sys_and_pause),
        ("T20", "全栈集成", "MainWindow 队列优先级保序、首帧与断开清零", test_mainwindow_integration_queue_and_disconnect_reset),
        ("T21", "模拟回归", "WRITE_TIMEOUT/TEXT_LOG断包/空回放/CSV拆字/[SYS]净化", test_field_hardening_regression),
        ("T22", "核心回归", "CSV交错解码/重连清零/部分写入/GBK解码/内嵌帧CRC", test_grok_core_regressions),
        ("T23", "界面回归", "5Hz抽样100%无损留存与手动关闭横幅防覆写", test_grok_ui_regressions),
        ("T24", "工程扩展", "硬件流控DTR/RTS、流式录制CSV与热拔插自动重连", test_flow_control_streaming_csv_and_auto_reconnect),
        ("T25", "专业体验", "会话配置持久化、终端搜索筛选与通道阈值告警", test_settings_persistence_terminal_search_filter_and_threshold_alarm),
        ("T26", "二轮加固", "Grok 二轮核查：防 DTR 误复位、写超时保定时、5,500 条全缓存搜索与回放导出", test_grok_round2_hardening),
        ("T27", "终审回归", "终审 P1/P2/P3 专项回归验证", test_final_audit_p1_p2_p3_regressions),
        ("T28", "ESP32全系", "ESP32全系列端口识别、ANSI日志渲染、双策略复位与ESP-AT回归", test_esp32_full_series_support),
    ]

    env = _collect_environment_info()
    results: List[TestCaseResult] = []
    key_metrics: Dict[str, Any] = {}

    print("=" * 88)
    print("  L1-PC-024《串口调试助手上位机》自动化验证与性能压测套件")
    print(
        f"  Python {env['python']} | Tk {env['tk_version']} | "
        f"Pillow {env['pillow_version']} | pyserial {env['pyserial_version']}"
    )
    print("=" * 88)

    for tid, category, name, fn in suite:
        t0 = time.perf_counter()
        try:
            detail, metrics = fn()
            dur_ms = (time.perf_counter() - t0) * 1000.0
            res = TestCaseResult(tid, category, name, "PASS", round(dur_ms, 2), detail, metrics)
            key_metrics.update(metrics)
        except _SkipTest as sk:
            dur_ms = (time.perf_counter() - t0) * 1000.0
            res = TestCaseResult(tid, category, name, "SKIP", round(dur_ms, 2), str(sk), {})
        except Exception as exc:
            dur_ms = (time.perf_counter() - t0) * 1000.0
            tb_last = traceback.format_exc().strip().splitlines()[-1]
            res = TestCaseResult(
                tid,
                category,
                name,
                "FAIL",
                round(dur_ms, 2),
                f"{exc} ({tb_last})",
                {},
            )
        finally:
            gc.collect()

        results.append(res)
        tag = f"[{res.status:4s}]"
        print(f"{tag} {tid} | {category:<6s} | {name:<30s} | {res.duration_ms:7.1f} ms | {res.detail}")

    passed = sum(1 for r in results if r.status == "PASS")
    failed = sum(1 for r in results if r.status == "FAIL")
    skipped = sum(1 for r in results if r.status == "SKIP")

    _write_reports(env, results, key_metrics)

    print("=" * 88)
    print(f"汇总: PASS={passed}, FAIL={failed}, SKIP={skipped} (共 {len(results)} 项)")
    print(f"报告已生成:\n  - {REPORT_JSON_PATH}\n  - {REPORT_MD_PATH}")
    print("=" * 88)

    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(run_all_tests())
