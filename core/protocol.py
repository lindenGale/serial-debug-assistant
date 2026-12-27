"""
L1-PC-024《串口调试助手上位机》二进制通信协议、CSV 兼容解析与帧同步状态机。

严格实现 PROTOCOL_AND_API.md 第 3 节与 5.3 节冻结规范：
1. 二进制帧格式（小端序 Little-Endian `<`）：
   [0xAA 0x55] + [frame_type: 1B] + [length: 1B (0..240)] + [payload: NB] + [crc8: 1B] + [0x0D 0x0A]
2. 校验算法：CRC-8 / SMBUS（Poly=0x07, Init=0x00, RefIn=False, RefOut=False, XorOut=0x00），
   标准自检值 crc8_smbus(b"123456789") == 0xF4，校验范围为 [frame_type, length, *payload]。
3. 兼容文本 CSV 协议：支持裸 CSV（2~4 浮点数）及 CH:/DATA: 前缀（1~4 浮点数），缺省通道右侧补 0.0。
4. ProtocolParser 状态机：支持 65536B 缓冲防溢出、1 字节断包续拼、百帧粘包拆解、
   AUTO 混流无感识别、CRC/帧尾/同步错帧计数与 uint16 回绕精确丢帧率计算。
"""

from __future__ import annotations

import math
import re
import struct
import time
from typing import Dict, List, Optional, Tuple

from core.codec import is_non_printable_control_byte
from core.models import (
    FRAME_HEADER,
    FRAME_TAIL,
    FrameType,
    LedAction,
    LedMode,
    LedState,
    MAX_PAYLOAD_LEN,
    ParsedFrame,
    ProtocolMode,
    ProtocolStats,
    SensorSample,
)

# 兼容 CSV 文本解析正则：支持可选 "CH:" 或 "DATA:" 前缀（不区分大小写）
_CSV_PREFIX_RE = re.compile(r"^(?:CH|DATA)\s*:\s*(.*)$", flags=re.IGNORECASE)
# 严格合法有限浮点数字面量（排除 nan/inf/下划线数字等非标准串口打印）
_FLOAT_TOKEN_RE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")

# 固定帧开销：2B 帧头 + 1B 类型 + 1B 长度 + 1B CRC8 + 2B 帧尾 = 7 字节
_FRAME_OVERHEAD = 7

# 合法的物理链路二进制帧类型集合（排除内部虚拟类型 CSV_SENSOR_4CH = 0xF0）
VALID_WIRE_FRAME_TYPES = frozenset(
    {
        int(FrameType.CMD_LED_CTRL),
        int(FrameType.DATA_SENSOR_4CH),
        int(FrameType.CMD_PING),
        int(FrameType.CMD_SET_RATE),
        int(FrameType.DATA_TEXT_LOG),
        int(FrameType.RSP_LED_STATE),
        int(FrameType.RSP_PONG),
    }
)
_VALID_WIRE_FRAME_TYPES = VALID_WIRE_FRAME_TYPES

# 定长二进制帧的期望载荷字节数（0x10 DATA_TEXT_LOG 为变长 0..240，不在此表内）
FIXED_PAYLOAD_LENGTHS: Dict[int, int] = {
    int(FrameType.CMD_LED_CTRL): 2,
    int(FrameType.RSP_LED_STATE): 2,
    int(FrameType.DATA_SENSOR_4CH): 18,
    int(FrameType.CMD_PING): 4,
    int(FrameType.RSP_PONG): 4,
    int(FrameType.CMD_SET_RATE): 2,
}


def _build_crc8_smbus_table() -> Tuple[int, ...]:
    """
    预计算 256 项 CRC-8/SMBUS 查找表（与按位循环完全等价，吞吐性能提升约 8 倍）。

    按位递推核心公式（对应下位机 C 语言 ch32_uart_demo.c）：
        Poly = 0x07, Init = 0x00
        每移出最高位为 1 时左移 1 位并异或 0x07，否则仅左移 1 位。
    """
    table: List[int] = []
    for byte_val in range(256):
        crc = byte_val
        for _ in range(8):
            if crc & 0x80:
                crc = ((crc << 1) ^ 0x07) & 0xFF
            else:
                crc = (crc << 1) & 0xFF
        table.append(crc)
    return tuple(table)


_CRC8_SMBUS_TABLE: Tuple[int, ...] = _build_crc8_smbus_table()


def crc8_smbus(data: bytes | bytearray | memoryview) -> int:
    """
    计算 CRC-8/SMBUS 校验值（Poly=0x07, Init=0x00, RefIn=False, RefOut=False, XorOut=0x00）。
    标准测试向量：crc8_smbus(b"123456789") == 0xF4。
    """
    crc = 0x00
    table = _CRC8_SMBUS_TABLE
    for b in data:
        crc = table[crc ^ b]
    return crc


def build_frame(frame_type: FrameType | int, payload: bytes = b"") -> bytes:
    """封装 AA 55 + type + len + payload + crc8 + 0D 0A；len > 240 时抛出 ValueError。"""
    ftype = int(frame_type)
    if not (0 <= ftype <= 0xFF):
        raise ValueError(f"非法帧类型 ID：{ftype}（必须在 0..255 范围内）")

    payload_bytes = bytes(payload)
    payload_len = len(payload_bytes)
    if payload_len > MAX_PAYLOAD_LEN:
        raise ValueError(
            f"载荷长度 {payload_len} 字节超过协议上限 {MAX_PAYLOAD_LEN} 字节"
        )

    body = bytes((ftype, payload_len)) + payload_bytes
    crc = crc8_smbus(body)
    return FRAME_HEADER + body + bytes((crc,)) + FRAME_TAIL


def build_led_ctrl_frame(action: LedAction, blink_period_ms: int = 500) -> bytes:
    """
    构造 0x01 CMD_LED_CTRL 帧（PC -> MCU，载荷 2B `<BB`）。
    blink_period_ms 自动按 10ms 步进限幅到 1..255，非 BLINK 模式时周期字段固定填 0。
    """
    act = LedAction(action)
    if act == LedAction.BLINK:
        period_x10ms = max(1, min(255, int(round(blink_period_ms / 10.0))))
    else:
        period_x10ms = 0
    payload = struct.pack("<BB", int(act), period_x10ms)
    return build_frame(FrameType.CMD_LED_CTRL, payload)


def build_led_state_frame(led_on: bool, mode: LedMode) -> bytes:
    """构造 0x81 RSP_LED_STATE 帧（MCU -> PC，载荷 2B `<BB`）。"""
    payload = struct.pack("<BB", 1 if led_on else 0, int(LedMode(mode)))
    return build_frame(FrameType.RSP_LED_STATE, payload)


def build_sensor_4ch_frame(
    seq: int,
    temp_c: float,
    voltage_v: float,
    rpm: float,
    custom_ch4: float,
) -> bytes:
    """构造 0x02 DATA_SENSOR_4CH 帧（MCU -> PC，载荷 18B `<Hffff`，seq 自动 & 0xFFFF）。"""
    payload = struct.pack(
        "<Hffff",
        int(seq) & 0xFFFF,
        float(temp_c),
        float(voltage_v),
        float(rpm),
        float(custom_ch4),
    )
    return build_frame(FrameType.DATA_SENSOR_4CH, payload)


def build_ping_frame(ping_id: int) -> bytes:
    """构造 0x04 CMD_PING 帧（PC -> MCU，载荷 4B `<I`）。"""
    payload = struct.pack("<I", int(ping_id) & 0xFFFFFFFF)
    return build_frame(FrameType.CMD_PING, payload)


def build_pong_frame(ping_id: int) -> bytes:
    """构造 0x84 RSP_PONG 帧（MCU -> PC，载荷 4B `<I`）。"""
    payload = struct.pack("<I", int(ping_id) & 0xFFFFFFFF)
    return build_frame(FrameType.RSP_PONG, payload)


def build_set_rate_frame(rate_hz: int) -> bytes:
    """构造 0x05 CMD_SET_RATE 帧（PC -> MCU，载荷 2B `<H`，采样率自动限幅 1..1000 Hz）。"""
    clamped = max(1, min(1000, int(rate_hz)))
    payload = struct.pack("<H", clamped)
    return build_frame(FrameType.CMD_SET_RATE, payload)


def build_text_log_frame(message: str) -> bytes:
    """
    构造 0x10 DATA_TEXT_LOG 帧（双向，UTF-8 编码）。
    超过 240 字节时按完整 UTF-8 字符边界安全截断，确保不会截断在多字节汉字中间。
    """
    raw = message.encode("utf-8")
    if len(raw) > MAX_PAYLOAD_LEN:
        cut = raw[:MAX_PAYLOAD_LEN]
        while cut:
            try:
                cut.decode("utf-8")
                break
            except UnicodeDecodeError:
                cut = cut[:-1]
        raw = cut
    return build_frame(FrameType.DATA_TEXT_LOG, raw)


def parse_csv_line(line: str, timestamp_s: Optional[float] = None) -> Optional[SensorSample]:
    """
    解析兼容文本 CSV 行，成功返回 SensorSample(source='csv')，否则返回 None。

    支持两种格式（见 PROTOCOL_AND_API.md 3.5 节）：
    1. 裸 CSV：'ch1,ch2,ch3,ch4'（允许 2~4 个有限浮点数，避免把单个日志编号误识别为波形）
    2. 带前缀：'CH:ch1,...' 或 'DATA:ch1,...'（大小写不敏感，允许 1~4 个有限浮点数）
    通道数不足 4 个时，右侧缺省通道自动补 0.0。
    """
    if not isinstance(line, str):
        return None
    stripped = line.strip()
    if not stripped:
        return None

    prefix_match = _CSV_PREFIX_RE.match(stripped)
    if prefix_match is not None:
        body = prefix_match.group(1).strip()
        min_channels = 1
    else:
        body = stripped
        min_channels = 2

    if not body:
        return None

    parts = [part.strip() for part in body.split(",")]
    if len(parts) < min_channels or len(parts) > 4:
        return None

    values: List[float] = []
    for part in parts:
        if not part or not _FLOAT_TOKEN_RE.fullmatch(part):
            return None
        try:
            val = float(part)
        except ValueError:
            return None
        if not math.isfinite(val):
            return None
        values.append(val)

    while len(values) < 4:
        values.append(0.0)

    ts = time.time() if timestamp_s is None else float(timestamp_s)
    return SensorSample(
        timestamp_s=ts,
        channels=(values[0], values[1], values[2], values[3]),
        seq=None,
        source="csv",
    )


class ProtocolParser:
    """
    二进制 + CSV 混流协议状态机。

    核心工作机制（方便答辩时向讲师讲解）：
    - 串口接收是“流式字节流”而非“整包交付”，可能出现断包（1 帧拆成多段）或粘包（多帧挤在同一段）。
    - 内部用 bytearray 充当流水线拼图缓存（上限 65536B 防内存泄漏），每次 feed() 不断循环提取完整帧，
      尚未收齐的半包尾部自动留在缓冲里，等待下一次 feed() 无缝拼接。
    """

    def __init__(
        self,
        mode: ProtocolMode = ProtocolMode.AUTO,
        max_buffer_size: int = 65536,
    ) -> None:
        self._mode: ProtocolMode = mode
        self._max_buffer_size: int = max(512, int(max_buffer_size))
        self._buffer: bytearray = bytearray()
        self._stats: ProtocolStats = ProtocolStats()
        self._first_sample_ts: Optional[float] = None

    @property
    def mode(self) -> ProtocolMode:
        return self._mode

    def set_mode(self, mode: ProtocolMode) -> None:
        """动态切换协议解析模式（AUTO / BINARY / TEXT_CSV），模式变化时清空残留半包缓冲。"""
        if mode != self._mode:
            self._mode = mode
            self._buffer.clear()

    @property
    def stats(self) -> ProtocolStats:
        return self._stats

    def reset(self) -> None:
        """清空流式接收缓存与全部协议统计计数。"""
        self._buffer.clear()
        self._stats.reset()
        self._first_sample_ts = None

    def _compute_elapsed(self, ts: float) -> float:
        if self._first_sample_ts is None:
            self._first_sample_ts = ts
            return 0.0
        return max(0.0, ts - self._first_sample_ts)

    def _update_sensor_seq_stats(self, seq: int) -> None:
        """
        基于 uint16 递增序号计算精确丢帧率（严格对齐 PROTOCOL_AND_API.md 3.6 节公式）：
        - delta == 0：重复帧，仅 received += 1；
        - 1 <= delta <= 32768：正常前向步进（支持 65535 -> 0 合法回绕），dropped += delta - 1；
        - delta > 32768：判定下位机复位/重启，重新锚定 last_seq。
        """
        seq_u16 = seq & 0xFFFF
        stats = self._stats
        if stats.last_seq is None:
            stats.last_seq = seq_u16
            stats.received_sensor_frames += 1
            stats.expected_sensor_frames += 1
            return

        delta = (seq_u16 - stats.last_seq) & 0xFFFF
        if delta == 0:
            stats.received_sensor_frames += 1
        elif 1 <= delta <= 32768:
            stats.dropped_frames += delta - 1
            stats.expected_sensor_frames += delta
            stats.received_sensor_frames += 1
            stats.last_seq = seq_u16
        else:
            # 序号大幅倒退，判定为下位机重启，重新建立序号基准
            stats.last_seq = seq_u16
            stats.received_sensor_frames += 1
            stats.expected_sensor_frames += 1

    def _decode_binary_payload(
        self,
        frame_type_val: int,
        raw_frame: bytes,
        payload: bytes,
        ts: float,
    ) -> Optional[ParsedFrame]:
        """将已通过帧头、帧尾和 CRC-8 校验的二进制载荷反序列化为 ParsedFrame。"""
        try:
            ftype = FrameType(frame_type_val)
        except ValueError:
            self._stats.sync_errors += 1
            return None

        sensor: Optional[SensorSample] = None
        led_state: Optional[LedState] = None
        ping_id: Optional[int] = None
        rate_hz: Optional[int] = None
        text_log: Optional[str] = None

        if ftype == FrameType.DATA_SENSOR_4CH:
            if len(payload) != 18:
                self._stats.sync_errors += 1
                return None
            seq, ch1, ch2, ch3, ch4 = struct.unpack("<Hffff", payload)
            self._update_sensor_seq_stats(seq)
            sensor = SensorSample(
                timestamp_s=ts,
                channels=(ch1, ch2, ch3, ch4),
                seq=seq,
                source="binary",
                elapsed_s=self._compute_elapsed(ts),
            )
        elif ftype == FrameType.RSP_LED_STATE:
            if len(payload) != 2:
                self._stats.sync_errors += 1
                return None
            led_on_u8, mode_u8 = struct.unpack("<BB", payload)
            try:
                led_mode = LedMode(mode_u8)
            except ValueError:
                self._stats.sync_errors += 1
                return None
            led_state = LedState(led_on=bool(led_on_u8), mode=led_mode)
        elif ftype == FrameType.CMD_LED_CTRL:
            if len(payload) != 2:
                self._stats.sync_errors += 1
                return None
        elif ftype in (FrameType.CMD_PING, FrameType.RSP_PONG):
            if len(payload) != 4:
                self._stats.sync_errors += 1
                return None
            (ping_id,) = struct.unpack("<I", payload)
        elif ftype == FrameType.CMD_SET_RATE:
            if len(payload) != 2:
                self._stats.sync_errors += 1
                return None
            (rate_hz,) = struct.unpack("<H", payload)
        elif ftype == FrameType.DATA_TEXT_LOG:
            text_log = payload.decode("utf-8", errors="replace")
        else:
            # 内部虚拟类型 CSV_SENSOR_4CH 不应出现在二进制帧中
            self._stats.sync_errors += 1
            return None

        self._stats.valid_frames += 1
        self._stats.binary_frames += 1
        return ParsedFrame(
            frame_type=ftype,
            timestamp_s=ts,
            raw_bytes=raw_frame,
            payload=payload,
            sensor=sensor,
            led_state=led_state,
            ping_id=ping_id,
            rate_hz=rate_hz,
            text_log=text_log,
        )

    def _try_parse_binary_at_head(
        self,
        ts: float,
    ) -> Tuple[str, Optional[ParsedFrame]]:
        """
        在已知 self._buffer 以 0xAA 0x55 开头时尝试解析一帧二进制数据。
        返回值状态：
        - ("NEED_MORE", None)：半包未收齐，需退出本次循环等待后续字节；
        - ("RETRY", None)：检测到错帧/假帧头并已消费相应字节，外层可继续解析；
        - ("PARSED", frame)：解析成功。
        """
        buf = self._buffer
        if len(buf) < 3:
            return "NEED_MORE", None

        frame_type_val = buf[2]
        if frame_type_val not in VALID_WIRE_FRAME_TYPES:
            self._stats.sync_errors += 1
            del buf[:1]
            return "RETRY", None

        if len(buf) < 4:
            return "NEED_MORE", None

        payload_len = buf[3]

        # 规则 3.1：length 超出协议上限 240 -> 假帧头，计 sync_errors 并仅丢弃 1 字节继续重同步
        if payload_len > MAX_PAYLOAD_LEN:
            self._stats.sync_errors += 1
            del buf[:1]
            return "RETRY", None

        # 定长二进制帧长度前置校验：避免假帧头（如 AA 55 02 30）进入 NEED_MORE 阻塞后续解析
        expected_fixed_len = FIXED_PAYLOAD_LENGTHS.get(frame_type_val)
        if expected_fixed_len is not None and payload_len != expected_fixed_len:
            self._stats.sync_errors += 1
            del buf[:1]
            return "RETRY", None

        total_len = payload_len + _FRAME_OVERHEAD
        if len(buf) < total_len:
            return "NEED_MORE", None

        # 规则 3.2：收齐期望长度但帧尾不是 0x0D 0x0A -> 计 tail_errors 与 sync_errors，仅丢 1 字节防止漏掉后续真帧头
        if buf[total_len - 2] != FRAME_TAIL[0] or buf[total_len - 1] != FRAME_TAIL[1]:
            self._stats.tail_errors += 1
            self._stats.sync_errors += 1
            del buf[:1]
            return "RETRY", None

        # 规则 3.3：帧尾匹配但 CRC-8 不一致 -> 计 1 次 crc_errors 并整帧消费，确保单帧 1-bit 翻转精确计数为 1
        body_view = memoryview(buf)[2 : 4 + payload_len]
        expected_crc = buf[4 + payload_len]
        actual_crc = crc8_smbus(body_view)
        body_view.release()

        if actual_crc != expected_crc:
            self._stats.crc_errors += 1
            del buf[:total_len]
            return "RETRY", None

        raw_frame = bytes(buf[:total_len])
        payload = bytes(buf[4 : 4 + payload_len])
        del buf[:total_len]

        parsed = self._decode_binary_payload(frame_type_val, raw_frame, payload, ts)
        if parsed is None:
            return "RETRY", None
        return "PARSED", parsed

    def _recover_from_false_header_in_auto(self) -> int:
        """
        在 AUTO 模式下，当队首 0xAA 0x55 因总字节数 < length + 7 返回 NEED_MORE 时，
        检测该 0xAA 0x55 是否为随机噪声假帧头并遮蔽了后续完整 CSV 行或完整二进制帧。
        若确认为假帧头，返回应跳过的前缀字节数（>0），否则返回 0 表示继续等待真半包。
        """
        buf = self._buffer
        if len(buf) < 4:
            return 0

        # DATA_TEXT_LOG (0x10) 载荷可合法携带任意 UTF-8 文本（包含形如 CSV 的换行内容），
        # 半包未收齐 CRC+帧尾前严禁对其运行 CSV 行扫描，避免拆毁正常分包的 DATA_TEXT_LOG 帧。
        if buf[2] != int(FrameType.DATA_TEXT_LOG):
            nl_idx = buf.find(b"\n", 2)
            if nl_idx != -1:
                for skip in (4, 3, 2, 1):
                    if skip <= nl_idx:
                        candidate = buf[skip : nl_idx + 1].decode("utf-8", errors="replace")
                        if parse_csv_line(candidate) is not None:
                            return skip

                line_start = nl_idx + 1
                while line_start < len(buf):
                    next_nl = buf.find(b"\n", line_start)
                    if next_nl == -1:
                        break
                    candidate = buf[line_start : next_nl + 1].decode("utf-8", errors="replace")
                    if parse_csv_line(candidate) is not None:
                        return line_start
                    line_start = next_nl + 1

        search_pos = 2
        while True:
            inner_hdr = buf.find(FRAME_HEADER, search_pos)
            if inner_hdr == -1 or inner_hdr + 4 > len(buf):
                break
            inner_type = buf[inner_hdr + 2]
            inner_len = buf[inner_hdr + 3]
            inner_expected_fixed = FIXED_PAYLOAD_LENGTHS.get(inner_type)
            inner_total = inner_len + _FRAME_OVERHEAD
            if (
                inner_type in VALID_WIRE_FRAME_TYPES
                and inner_len <= MAX_PAYLOAD_LEN
                and (inner_expected_fixed is None or inner_len == inner_expected_fixed)
                and inner_hdr + inner_total <= len(buf)
                and buf[inner_hdr + inner_total - 2] == FRAME_TAIL[0]
                and buf[inner_hdr + inner_total - 1] == FRAME_TAIL[1]
            ):
                inner_body = memoryview(buf)[inner_hdr + 2 : inner_hdr + 4 + inner_len]
                inner_crc = crc8_smbus(inner_body)
                inner_body.release()
                if inner_crc == buf[inner_hdr + 4 + inner_len]:
                    return inner_hdr
            search_pos = inner_hdr + 1

        return 0

    def _parse_csv_mode(self, ts: float, frames: List[ParsedFrame]) -> None:
        """纯文本 CSV 模式解析：按行切分，忽略普通文本行，提取合法 CSV 样本。"""
        buf = self._buffer
        while True:
            nl_idx = buf.find(b"\n")
            if nl_idx == -1:
                break
            raw_line = bytes(buf[: nl_idx + 1])
            del buf[: nl_idx + 1]
            line_text = raw_line.decode("utf-8", errors="replace")
            sample = parse_csv_line(line_text, timestamp_s=ts)
            if sample is not None:
                sample_with_elapsed = SensorSample(
                    timestamp_s=sample.timestamp_s,
                    channels=sample.channels,
                    seq=None,
                    source="csv",
                    elapsed_s=self._compute_elapsed(ts),
                )
                self._stats.valid_frames += 1
                self._stats.csv_frames += 1
                frames.append(
                    ParsedFrame(
                        frame_type=FrameType.CSV_SENSOR_4CH,
                        timestamp_s=ts,
                        raw_bytes=raw_line,
                        payload=raw_line.strip(),
                        sensor=sample_with_elapsed,
                    )
                )

    def _parse_binary_mode(self, ts: float, frames: List[ParsedFrame]) -> None:
        """纯二进制模式解析：跳过所有非 0xAA 0x55 同步字并记录 sync_errors。"""
        buf = self._buffer
        while buf:
            if len(buf) == 1:
                if buf[0] == FRAME_HEADER[0]:
                    # 仅剩单字节 0xAA，可能是跨包帧头的首字节，保留待续
                    break
                del buf[:1]
                self._stats.sync_errors += 1
                continue

            if buf[0] != FRAME_HEADER[0] or buf[1] != FRAME_HEADER[1]:
                hdr_idx = buf.find(FRAME_HEADER)
                if hdr_idx == -1:
                    # 整个缓存中未找到 AA 55，若末尾是 0xAA 则保留最后 1 字节，其余丢弃
                    keep = 1 if buf[-1] == FRAME_HEADER[0] else 0
                    discard = len(buf) - keep
                    if discard > 0:
                        del buf[:discard]
                        self._stats.sync_errors += discard
                    break
                del buf[:hdr_idx]
                self._stats.sync_errors += hdr_idx
                continue

            status, frame = self._try_parse_binary_at_head(ts)
            if status == "NEED_MORE":
                break
            if status == "PARSED" and frame is not None:
                frames.append(frame)

    def _parse_auto_mode(self, ts: float, frames: List[ParsedFrame]) -> None:
        """
        AUTO 混流模式解析（严格对齐 PROTOCOL_AND_API.md 3.6 节第 4 条）：
        - 队首为 0xAA 0x55（或仅剩 0xAA）优先走二进制帧解析，防止二进制载荷内的 0x0A 被误认为文本换行；
        - 否则在队首之后比较最早出现的 '\\n' 与 '0xAA 0x55'：
          * 先见 '\\n' -> 按文本行尝试 CSV 解析（普通串口日志不计 sync_errors）；
          * 先见 '0xAA 0x55' -> 跳过前缀字节对齐帧头（若前缀含非文本控制字节则计 sync_errors）。
        """
        buf = self._buffer
        while buf:
            if len(buf) == 1 and buf[0] == FRAME_HEADER[0]:
                # 等待下一字节确认是否为 0x55
                break

            if len(buf) >= 2 and buf[0] == FRAME_HEADER[0] and buf[1] == FRAME_HEADER[1]:
                status, frame = self._try_parse_binary_at_head(ts)
                if status == "NEED_MORE":
                    recover_skip = self._recover_from_false_header_in_auto()
                    if recover_skip > 0:
                        self._stats.sync_errors += 1
                        del buf[:recover_skip]
                        continue
                    break
                if status == "PARSED" and frame is not None:
                    frames.append(frame)
                continue

            nl_idx = buf.find(b"\n")
            hdr_idx = buf.find(FRAME_HEADER)

            if nl_idx == -1 and hdr_idx == -1:
                # 既无完整文本行也无二进制帧头，保留半包等待下次 feed()
                break

            if nl_idx != -1 and (hdr_idx == -1 or nl_idx < hdr_idx):
                raw_line = bytes(buf[: nl_idx + 1])
                del buf[: nl_idx + 1]
                line_text = raw_line.decode("utf-8", errors="replace")
                sample = parse_csv_line(line_text, timestamp_s=ts)
                if (
                    sample is None
                    and len(raw_line) > 3
                    and raw_line[0] == FRAME_HEADER[1]
                ):
                    skip_order = (
                        (3, 2, 1)
                        if raw_line[1] in VALID_WIRE_FRAME_TYPES
                        else (1, 2, 3)
                    )
                    for skip in skip_order:
                        if skip < len(raw_line):
                            candidate = raw_line[skip:].decode("utf-8", errors="replace")
                            sample = parse_csv_line(candidate, timestamp_s=ts)
                            if sample is not None:
                                raw_line = raw_line[skip:]
                                break
                if sample is not None:
                    sample_with_elapsed = SensorSample(
                        timestamp_s=sample.timestamp_s,
                        channels=sample.channels,
                        seq=None,
                        source="csv",
                        elapsed_s=self._compute_elapsed(ts),
                    )
                    self._stats.valid_frames += 1
                    self._stats.csv_frames += 1
                    frames.append(
                        ParsedFrame(
                            frame_type=FrameType.CSV_SENSOR_4CH,
                            timestamp_s=ts,
                            raw_bytes=raw_line,
                            payload=raw_line.strip(),
                            sensor=sample_with_elapsed,
                        )
                    )
                continue

            # hdr_idx != -1 且早于 nl_idx（或无 nl_idx）
            prefix = bytes(buf[:hdr_idx])
            del buf[:hdr_idx]
            if any(is_non_printable_control_byte(b) for b in prefix):
                self._stats.sync_errors += 1

    def _parse_by_mode(self, ts: float, frames: List[ParsedFrame]) -> None:
        if self._mode == ProtocolMode.TEXT_CSV:
            self._parse_csv_mode(ts, frames)
        elif self._mode == ProtocolMode.BINARY:
            self._parse_binary_mode(ts, frames)
        else:
            self._parse_auto_mode(ts, frames)

    def feed(self, chunk: bytes, timestamp_s: Optional[float] = None) -> List[ParsedFrame]:
        """喂入任意长度串口字节流（支持断包/粘包/混流），返回本次解析出的所有有效 ParsedFrame。"""
        ts = time.time() if timestamp_s is None else float(timestamp_s)

        if chunk:
            self._buffer.extend(chunk)

        frames: List[ParsedFrame] = []
        self._parse_by_mode(ts, frames)

        # 规则 1：内部缓冲区上限保护（65536B），仅在解析消费后若未解析残余仍超限时截断，防止单次喂入 >64KB 合法帧被误裁
        if len(self._buffer) > self._max_buffer_size:
            overflow = len(self._buffer) - self._max_buffer_size
            del self._buffer[:overflow]
            self._stats.sync_errors += 1
            self._parse_by_mode(ts, frames)

        return frames
