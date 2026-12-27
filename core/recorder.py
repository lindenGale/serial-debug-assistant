"""
L1-PC-024《串口调试助手上位机》日志导出、波形录制与波形回放状态机。

主要功能（对应 PROTOCOL_AND_API.md 第 5.5 节）：
1. export_logs_txt / export_logs_csv：基于 LogRecord.raw_bytes 无损导出文本/HEX 日志，
   CSV 统一使用 UTF-8-SIG（带 BOM），确保 Windows 下 Microsoft Excel 直接双击打开中文无乱码。
2. save_waveform_csv / load_waveform_csv：保存与加载 4 通道波形录制文件（带 # 元数据注释头
   与 elapsed_s 相对时间列，保留通道名称与采样序号）。
3. WaveformPlayback：支持 0.25x ~ 4.0x 倍速播放、暂停、停止、进度条双向拖拽定位与窗口切片，
   到达末尾自动暂停，再次点击播放自动从头重放。
"""

from __future__ import annotations

import codecs
import csv
from datetime import datetime
import json
import math
import os
from pathlib import Path
import re
import struct
import threading
import time
from typing import Any, List, Optional, Sequence, TextIO, Tuple

from core.codec import (
    IncrementalTextDecoder,
    decode_bytes,
    format_hex,
    format_timestamp_ms,
)
from core.esp32_support import (
    keep_sgr_only_bytes,
    split_incomplete_ansi_tail,
    strip_ansi_bytes,
    strip_lone_esc_bytes,
)
from core.models import (
    DEFAULT_CHANNEL_NAMES,
    FRAME_HEADER,
    FrameType,
    LogRecord,
    MAX_PAYLOAD_LEN,
    SensorSample,
    TextEncoding,
)
from core.protocol import (
    FIXED_PAYLOAD_LENGTHS,
    VALID_WIRE_FRAME_TYPES,
    crc8_smbus,
    parse_csv_line,
)

_CSV_FORMULA_PREFIXES: Tuple[str, ...] = ("=", "+", "-", "@", "\t", "\r")

# 除 \t(0x09)、\n(0x0A)、\r(0x0D) 外的不可打印 ASCII 控制字节（0x00..0x1F 与 0x7F）
_BINARY_CTRL_RE = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# 排除 0x1B (ESC) 后的纯二进制/异常控制字节，用于识别含孤立 ESC 的正常文本流
_NON_ESC_BINARY_CTRL_RE = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1a\x1c-\x1f\x7f]")

# 定长二进制协议帧的期望载荷字节数（复用 core.protocol.FIXED_PAYLOAD_LENGTHS 单一真源）
_FIXED_FRAME_PLEN = FIXED_PAYLOAD_LENGTHS

# 智能文本模式下所有结构化协议帧/诊断行的起始前缀元组（供终端分行对齐判断）
SMART_FRAME_LINE_PREFIXES: Tuple[str, ...] = (
    "[传感器帧",
    "[LED控制帧",
    "[LED状态帧",
    "[PING请求帧",
    "[PONG响应帧",
    "[采样率设置帧",
    "[MCU日志帧",
    "[CRC校验错帧",
    "[二进制协议帧",
    "[异常乱码/二进制",
)


def _format_binary_frame(
    ft: int,
    plen: int,
    payload: bytes,
    received_crc: int,
    computed_crc: int,
) -> str:
    """将完整二进制协议帧（含 CRC 校验错帧）格式化为人类可读的中文终端行（末尾带 \\n）。"""
    if computed_crc != received_crc:
        return (
            f"[CRC校验错帧] 类型=0x{ft:02X} 长度={plen}B "
            f"(期望CRC=0x{computed_crc:02X}≠收到0x{received_crc:02X}, 已拦截)\n"
        )

    if ft == int(FrameType.DATA_SENSOR_4CH) and plen == 18:
        seq, temp_c, voltage_v, rpm, custom_ch4 = struct.unpack("<Hffff", payload)
        return (
            f"[传感器帧 #{seq}] 温度={temp_c:.2f}℃  电压={voltage_v:.3f}V  "
            f"转速={rpm:.1f}RPM  CH4={custom_ch4:.3f}\n"
        )

    if ft == int(FrameType.CMD_LED_CTRL) and plen == 2:
        act, period_x10 = struct.unpack("<BB", payload)
        action_map = {
            0: "关灯(OFF)",
            1: "开灯(ON)",
            2: "翻转(TOGGLE)",
            3: f"闪烁(BLINK {period_x10 * 10}ms)",
        }
        action_str = action_map.get(act, f"未知({act})")
        return f"[LED控制帧] 指令={action_str}\n"

    if ft == int(FrameType.RSP_LED_STATE) and plen == 2:
        led_on, mode_u8 = struct.unpack("<BB", payload)
        mode_map = {
            0: "关灯(OFF)",
            1: "常亮(ON)",
            2: "翻转(TOGGLE)",
            3: "闪烁(BLINK)",
        }
        mode_str = mode_map.get(mode_u8, f"未知({mode_u8})")
        state_str = "点亮(ON)" if led_on else "熄灭(OFF)"
        return f"[LED状态帧] 当前={state_str} · 模式={mode_str}\n"

    if ft == int(FrameType.CMD_PING) and plen == 4:
        (ping_id,) = struct.unpack("<I", payload)
        return f"[PING请求帧] ID=0x{ping_id:08X}\n"

    if ft == int(FrameType.RSP_PONG) and plen == 4:
        (ping_id,) = struct.unpack("<I", payload)
        return f"[PONG响应帧] ID=0x{ping_id:08X}\n"

    if ft == int(FrameType.CMD_SET_RATE) and plen == 2:
        (rate_hz,) = struct.unpack("<H", payload)
        return f"[采样率设置帧] 目标频率={rate_hz} Hz\n"

    if ft == int(FrameType.DATA_TEXT_LOG):
        if not payload:
            text = ""
        elif _BINARY_CTRL_RE.search(payload) is not None:
            text = f"HEX({format_hex(payload[:24])}{' ...' if len(payload) > 24 else ''})"
        else:
            try:
                text = payload.decode("utf-8", errors="strict")
            except UnicodeDecodeError:
                try:
                    text = payload.decode("gbk", errors="strict")
                except UnicodeDecodeError:
                    text = f"HEX({format_hex(payload[:24])}{' ...' if len(payload) > 24 else ''})"
        text = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ").strip()
        return f"[MCU日志帧] {text}\n"

    return f"[二进制协议帧] 类型=0x{ft:02X} 长度={plen}B 数据={format_hex(payload[:24])}\n"


class SmartStreamTextFormatter:
    """
    终端与日志文本模式（UTF-8 / GBK）下的智能协议帧识别与零乱码流式解码器。

    核心防线：
    1. 在把原始字节送入文本解码器前，优先在 UTF-8 与 GBK 双模式下识别并提取
       `0xAA 0x55 ... 0x0D 0x0A` 二进制协议帧（支持跨记录断包续拼与多帧粘包拆解），
       将其渲染为清晰可读的中文工程语义行；
    2. 自动识别帧结构完整但 CRC-8 不匹配的错帧，渲染为 `[CRC校验错帧] ...`；
    3. 对非协议帧的正常文本/CSV 字节流，支持 UTF-8（3B 汉字）与 GBK（2B 汉字）逐字节
       跨包无缝拼接（0 个 `\\ufffd`）；
    4. 对含不可打印控制字节或非法编码字节的波特率失配乱码流，自动渲染为
       `[异常乱码/二进制 NB] ...`，确保 `\\ufffd` 与生僻字乱码绝不进入终端视图。
    """

    def __init__(
        self,
        encoding: TextEncoding = TextEncoding.UTF8,
        *,
        preserve_ansi: bool = False,
    ) -> None:
        self._encoding: TextEncoding = (
            encoding if isinstance(encoding, TextEncoding) else TextEncoding.UTF8
        )
        self._preserve_ansi: bool = bool(preserve_ansi)
        self._buf: bytearray = bytearray()
        self._ansi_sgr_open: bool = False

    @property
    def encoding(self) -> TextEncoding:
        return self._encoding

    def set_encoding(self, encoding: TextEncoding) -> None:
        self._encoding = (
            encoding if isinstance(encoding, TextEncoding) else TextEncoding.UTF8
        )
        self._buf.clear()
        self._ansi_sgr_open = False

    def reset(self) -> None:
        self._buf.clear()
        self._ansi_sgr_open = False

    @staticmethod
    def _format_garble_line(raw_part: bytes) -> str:
        stripped = raw_part.rstrip(b"\r\n")
        target = stripped if stripped else raw_part
        hex_preview = format_hex(target[:24])
        ellipsis = " ..." if len(target) > 24 else ""
        return f"[异常乱码/二进制 {len(target)}B] {hex_preview}{ellipsis}\n"

    @staticmethod
    def _is_incomplete_multibyte_prefix(tail_bytes: bytes, enc: str) -> bool:
        if not tail_bytes or len(tail_bytes) > 3:
            return False
        inc = codecs.getincrementaldecoder(enc)("strict")
        try:
            out = inc.decode(tail_bytes, final=False)
            return out == ""
        except UnicodeDecodeError:
            return False

    @staticmethod
    def _has_shadowed_frame_or_csv(buf: bytearray, idx: int) -> bool:
        if idx + 2 >= len(buf) or buf[idx + 2] != int(FrameType.DATA_TEXT_LOG):
            nl_idx = buf.find(b"\n", idx + 2)
            if nl_idx != -1:
                for skip in (4, 3, 2, 1):
                    if idx + skip <= nl_idx:
                        candidate = buf[idx + skip : nl_idx + 1].decode("utf-8", errors="replace")
                        if parse_csv_line(candidate) is not None:
                            return True
                line_start = nl_idx + 1
                while line_start < len(buf):
                    next_nl = buf.find(b"\n", line_start)
                    if next_nl == -1:
                        break
                    candidate = buf[line_start : next_nl + 1].decode("utf-8", errors="replace")
                    if parse_csv_line(candidate) is not None:
                        return True
                    line_start = next_nl + 1

        search_pos = idx + 2
        while True:
            inner_hdr = buf.find(FRAME_HEADER, search_pos)
            if inner_hdr == -1 or inner_hdr + 4 > len(buf):
                break
            inner_type = buf[inner_hdr + 2]
            inner_len = buf[inner_hdr + 3]
            expected_inner = FIXED_PAYLOAD_LENGTHS.get(inner_type)
            inner_total = inner_len + 7
            if (
                inner_type in VALID_WIRE_FRAME_TYPES
                and inner_len <= MAX_PAYLOAD_LEN
                and (expected_inner is None or inner_len == expected_inner)
                and inner_hdr + inner_total <= len(buf)
                and buf[inner_hdr + inner_total - 2] == 0x0D
                and buf[inner_hdr + inner_total - 1] == 0x0A
                and crc8_smbus(buf[inner_hdr + 2 : inner_hdr + 4 + inner_len])
                == buf[inner_hdr + 4 + inner_len]
            ):
                return True
            search_pos = inner_hdr + 1

        return False

    @staticmethod
    def _has_ctrl_bytes(segment: bytes) -> bool:
        if _BINARY_CTRL_RE.search(segment) is None:
            return False
        if 0x1B not in segment:
            return True
        return _BINARY_CTRL_RE.search(strip_ansi_bytes(segment)) is not None

    def _inspect_frame_at(
        self,
        buf: bytearray,
        idx: int,
        *,
        text_start: int,
        final: bool,
    ) -> Tuple[str, int]:
        rem_len = len(buf) - idx
        if rem_len == 1:
            if final:
                return "NONE", 0
            if idx > text_start:
                seg = bytes(buf[text_start:idx])
                if self._has_ctrl_bytes(seg) and buf[idx - 1] not in (0x0A, 0x0D):
                    return "NONE", 0
                seg_plus = bytes(buf[text_start : idx + 1])
                if not self._has_ctrl_bytes(seg_plus):
                    stripped_plus = strip_ansi_bytes(seg_plus)
                    try:
                        stripped_plus.decode(
                            self._encoding.value, errors="strict"
                        )
                        return "NONE", 0
                    except UnicodeDecodeError as exc:
                        if 2 <= (len(stripped_plus) - exc.start) <= 3:
                            tail_mb = stripped_plus[exc.start :]
                            if self._is_incomplete_multibyte_prefix(
                                tail_mb, self._encoding.value
                            ):
                                return "NONE", 0
            return "PARTIAL", 0

        if buf[idx + 1] != 0x55:
            return "NONE", 0

        if rem_len == 2:
            if final:
                return "NONE", 0
            if (
                idx > text_start
                and self._has_ctrl_bytes(bytes(buf[text_start:idx]))
                and buf[idx - 1] not in (0x0A, 0x0D)
            ):
                return "NONE", 0
            return "PARTIAL", 0

        ft = buf[idx + 2]
        if ft not in VALID_WIRE_FRAME_TYPES:
            return "NONE", 0

        if rem_len == 3:
            if final:
                return "NONE", 0
            if (
                idx > text_start
                and self._has_ctrl_bytes(bytes(buf[text_start:idx]))
                and buf[idx - 1] not in (0x0A, 0x0D)
            ):
                return "NONE", 0
            return "PARTIAL", 0

        plen = buf[idx + 3]
        if plen > MAX_PAYLOAD_LEN:
            return "NONE", 0

        expected_plen = _FIXED_FRAME_PLEN.get(ft)
        if expected_plen is not None and plen != expected_plen:
            return "NONE", 0

        total_len = plen + 7
        if rem_len >= total_len:
            if buf[idx + total_len - 2] != 0x0D or buf[idx + total_len - 1] != 0x0A:
                return "NONE", 0
            return "FRAME", total_len

        if final:
            return "NONE", 0

        if self._has_shadowed_frame_or_csv(buf, idx):
            return "NONE", 0

        return "PARTIAL", 0

    def _decode_single_text_block(
        self,
        raw_block: bytes,
        *,
        is_tail: bool,
    ) -> Tuple[str, bytes]:
        if not raw_block:
            return "", b""

        enc = self._encoding.value
        if 0x1B not in raw_block:
            if _BINARY_CTRL_RE.search(raw_block) is not None:
                return self._format_garble_line(raw_block), b""
            try:
                return raw_block.decode(enc, errors="strict"), b""
            except UnicodeDecodeError as exc:
                if is_tail and 0 < (len(raw_block) - exc.start) <= 3:
                    prefix_bytes = raw_block[: exc.start]
                    tail_bytes = raw_block[exc.start :]
                    if self._is_incomplete_multibyte_prefix(tail_bytes, enc):
                        prefix_text = (
                            prefix_bytes.decode(enc, errors="strict") if prefix_bytes else ""
                        )
                        return prefix_text, tail_bytes
                return self._format_garble_line(raw_block), b""

        head, ansi_tail = split_incomplete_ansi_tail(raw_block)
        out_leftover = ansi_tail if is_tail else b""
        if not head:
            return "", out_leftover

        stripped = strip_ansi_bytes(head)
        if _NON_ESC_BINARY_CTRL_RE.search(stripped) is not None:
            return self._format_garble_line(raw_block), b""

        if self._preserve_ansi:
            target = keep_sgr_only_bytes(head)
            if 0x1B in stripped:
                target = strip_lone_esc_bytes(target)
        else:
            target = stripped.replace(b"\x1b", b"") if 0x1B in stripped else stripped
        try:
            return target.decode(enc, errors="strict"), out_leftover
        except UnicodeDecodeError as exc:
            if is_tail and not out_leftover and 0 < (len(target) - exc.start) <= 3:
                prefix_bytes = target[: exc.start]
                tail_bytes = target[exc.start :]
                if self._is_incomplete_multibyte_prefix(tail_bytes, enc):
                    prefix_text = (
                        prefix_bytes.decode(enc, errors="strict") if prefix_bytes else ""
                    )
                    return prefix_text, tail_bytes
            return self._format_garble_line(raw_block), b""

    def _decode_non_frame_chunk(
        self,
        raw_seg: bytes,
        *,
        is_tail: bool,
    ) -> Tuple[str, bytes]:
        if not raw_seg:
            return "", b""

        # 快速路径：整段无不可打印控制字节
        if _BINARY_CTRL_RE.search(raw_seg) is None:
            text_out, leftover = self._decode_single_text_block(raw_seg, is_tail=is_tail)
            if not text_out.startswith("[异常乱码/二进制") or b"\n" not in raw_seg:
                return text_out, leftover

        # 慢速路径：段内含不可打印控制字节或局部乱码（或含 ESP-IDF ANSI 颜色 ESC），
        # 先按块尝试（支持完整 ANSI 序列），失败或包含换行符时按行隔离保护正常行
        if 0x1B in raw_seg:
            text_out, leftover = self._decode_single_text_block(raw_seg, is_tail=is_tail)
            if not text_out.startswith("[异常乱码/二进制"):
                return text_out, leftover

        if b"\n" not in raw_seg:
            return self._format_garble_line(raw_seg), b""

        lines = raw_seg.splitlines(keepends=True)
        out_parts: List[str] = []
        leftover_out = b""
        for i, ln in enumerate(lines):
            line_is_tail = is_tail and (i == len(lines) - 1) and not ln.endswith(b"\n")
            part_text, part_leftover = self._decode_single_text_block(
                ln, is_tail=line_is_tail
            )
            if part_text:
                if (
                    part_text.startswith("[异常乱码/二进制")
                    and out_parts
                    and not out_parts[-1].endswith(("\n", "\r"))
                ):
                    out_parts.append("\n")
                out_parts.append(part_text)
            if part_leftover:
                leftover_out = part_leftover
        return "".join(out_parts), leftover_out

    @staticmethod
    def _append_structured_line(out: List[str], line: str) -> None:
        if out and not out[-1].endswith(("\n", "\r")):
            out.append("\n")
        out.append(line)

    def _update_ansi_state(self, text_part: str) -> None:
        if not self._preserve_ansi or not text_part or "\x1b[" not in text_part:
            return
        idx = text_part.rfind("\x1b[")
        end_m = text_part.find("m", idx)
        if end_m != -1:
            params = text_part[idx + 2 : end_m]
            self._ansi_sgr_open = params not in ("", "0", "39")

    def feed(self, chunk: bytes, *, final: bool = False) -> str:
        """喂入新到达的原始字节块，返回本次可安全显示的文本字符串（保证 0 个 \\ufffd）。"""
        if not chunk and not (final and self._buf):
            return ""

        # C 级超快路径：无历史半包残余、不含 0xAA 帧头字节且无不可打印控制字节（如 5000x4KB 纯文本/CSV 流）
        if (
            not self._buf
            and not final
            and 0xAA not in chunk
            and _BINARY_CTRL_RE.search(chunk) is None
        ):
            try:
                return chunk.decode(self._encoding.value, errors="strict")
            except UnicodeDecodeError:
                pass

        if chunk:
            self._buf.extend(chunk)

        buf = self._buf
        out: List[str] = []
        pos = 0
        search_pos = 0
        buf_len = len(buf)

        while pos < buf_len:
            aa_idx = buf.find(0xAA, search_pos)
            if aa_idx == -1:
                raw_seg = bytes(buf[pos:])
                text_part, leftover = self._decode_non_frame_chunk(
                    raw_seg, is_tail=(not final)
                )
                if text_part:
                    self._update_ansi_state(text_part)
                    if text_part.startswith(SMART_FRAME_LINE_PREFIXES):
                        self._append_structured_line(out, text_part)
                    else:
                        out.append(text_part)
                buf.clear()
                if leftover:
                    buf.extend(leftover)
                break

            kind, frame_len = self._inspect_frame_at(
                buf, aa_idx, text_start=pos, final=final
            )
            if kind == "NONE":
                search_pos = aa_idx + 1
                continue

            if aa_idx > pos:
                raw_seg = bytes(buf[pos:aa_idx])
                text_part, _ = self._decode_non_frame_chunk(raw_seg, is_tail=False)
                if text_part:
                    self._update_ansi_state(text_part)
                    if text_part.startswith(SMART_FRAME_LINE_PREFIXES):
                        self._append_structured_line(out, text_part)
                    else:
                        out.append(text_part)

            if kind == "PARTIAL":
                del buf[:aa_idx]
                break

            # kind == "FRAME"
            if self._preserve_ansi and self._ansi_sgr_open:
                out.append("\x1b[0m")
                self._ansi_sgr_open = False
            ft = buf[aa_idx + 2]
            plen = buf[aa_idx + 3]
            payload = bytes(buf[aa_idx + 4 : aa_idx + 4 + plen])
            received_crc = buf[aa_idx + 4 + plen]
            computed_crc = crc8_smbus(buf[aa_idx + 2 : aa_idx + 4 + plen])
            frame_line = _format_binary_frame(
                ft, plen, payload, received_crc, computed_crc
            )
            self._append_structured_line(out, frame_line)

            pos = aa_idx + frame_len
            search_pos = pos
            if pos >= buf_len:
                buf.clear()
                break

        return "".join(out)


def format_smart_text_bytes(
    data: bytes,
    encoding: TextEncoding = TextEncoding.UTF8,
) -> str:
    """将单段完整原始字节（如单条 TX 记录）按智能协议帧识别与零乱码规则格式化为可读文本。"""
    if not data:
        return ""
    return SmartStreamTextFormatter(encoding=encoding).feed(bytes(data), final=True)


def _sanitize_csv_cell(value: str) -> str:
    """
    防御 CSV 公式注入（CSV Formula Injection）：
    若非空字符串首字符（或跳过前导 ASCII 空格后的首字符）为 '=', '+', '-', '@', '\\t', '\\r'：
    - 若本身是合法的有限浮点数（如 '-1.25'、'+3.30'），保留原值；
    - 否则前置单引号 "'" 转义，防止 Excel / WPS / LibreOffice 将日志或通道名当作公式执行。
    """
    if not value:
        return value
    lstripped = value.lstrip(" ")
    if not lstripped:
        return value
    if value[0] in _CSV_FORMULA_PREFIXES or lstripped[0] in _CSV_FORMULA_PREFIXES:
        if (
            lstripped[0] in ("+", "-")
            and "\t" not in value
            and "\r" not in value
            and "\n" not in value
        ):
            try:
                if math.isfinite(float(value.strip())):
                    return value
            except ValueError:
                pass
        return "'" + value
    return value


def _unsanitize_csv_cell(value: str) -> str:
    """还原经 _sanitize_csv_cell 转义的单元格文本（用于无 # 元数据注释时从 CSV 表头回读通道名）。"""
    if len(value) >= 2 and value.startswith("'"):
        rest = value[1:]
        rest_lstripped = rest.lstrip(" ")
        if rest[0] in _CSV_FORMULA_PREFIXES or (
            rest_lstripped and rest_lstripped[0] in _CSV_FORMULA_PREFIXES
        ):
            return rest
    return value


def _ensure_parent_dir(path: str | Path) -> Path:
    file_path = Path(path)
    if file_path.parent and not file_path.parent.exists():
        file_path.parent.mkdir(parents=True, exist_ok=True)
    return file_path


def _normalize_channel_names(
    names: Sequence[str],
) -> Tuple[str, str, str, str]:
    cleaned = [str(n).strip() for n in names if str(n).strip()]
    result = list(cleaned[:4])
    while len(result) < 4:
        result.append(DEFAULT_CHANNEL_NAMES[len(result)])
    return (result[0], result[1], result[2], result[3])


def export_logs_txt(
    path: str | Path,
    records: Sequence[LogRecord],
    *,
    hex_mode: bool = False,
    encoding: TextEncoding = TextEncoding.UTF8,
    include_timestamp: bool = True,
) -> int:
    """导出 RX/TX 日志到 .txt（UTF-8），基于 raw_bytes 无损渲染（文本模式自动解析二进制协议帧），返回导出条数（原子写入防半截损坏文件）。"""
    file_path = _ensure_parent_dir(path)
    tmp_path = file_path.with_name(f".{file_path.name}.{os.getpid()}.tmp")
    count = 0
    rx_formatter = SmartStreamTextFormatter(encoding=encoding)
    last_rx_idx = -1
    for idx, r in enumerate(records):
        if r.direction != "TX":
            last_rx_idx = idx

    try:
        with tmp_path.open("w", encoding="utf-8", newline="\n") as fp:
            for idx, rec in enumerate(records):
                if include_timestamp:
                    ts_str = format_timestamp_ms(rec.timestamp_s, with_date=True)
                    prefix = f"[{ts_str}] [{rec.direction}] "
                else:
                    prefix = f"[{rec.direction}] "

                if hex_mode:
                    body = format_hex(rec.raw_bytes)
                    fp.write(f"{prefix}{body}\n")
                else:
                    if rec.direction == "TX":
                        formatted = format_smart_text_bytes(
                            rec.raw_bytes, encoding=encoding
                        )
                    else:
                        formatted = rx_formatter.feed(
                            rec.raw_bytes, final=(idx == last_rx_idx)
                        )
                    cleaned = (
                        formatted.replace("\r\n", "\n")
                        .replace("\r", "\n")
                        .rstrip("\n")
                    )
                    if cleaned:
                        for sub_line in cleaned.split("\n"):
                            fp.write(f"{prefix}{sub_line}\n")

                count += 1
            fp.flush()
        os.replace(tmp_path, file_path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
    return count


def export_logs_csv(
    path: str | Path,
    records: Sequence[LogRecord],
    *,
    encoding: TextEncoding = TextEncoding.UTF8,
) -> int:
    """
    导出 RX/TX 日志到 .csv（UTF-8-SIG 兼容 Excel，含 CSV 公式注入防护与原子写入）。
    冻结列顺序：timestamp_iso, timestamp_ms, direction, byte_len, hex, text。
    """
    file_path = _ensure_parent_dir(path)
    tmp_path = file_path.with_name(f".{file_path.name}.{os.getpid()}.tmp")
    count = 0
    rx_formatter = SmartStreamTextFormatter(encoding=encoding)
    last_rx_idx: Optional[int] = None
    for idx, r in enumerate(records):
        if r.direction != "TX":
            last_rx_idx = idx

    try:
        with tmp_path.open("w", encoding="utf-8-sig", newline="") as fp:
            writer = csv.writer(fp)
            writer.writerow(
                ["timestamp_iso", "timestamp_ms", "direction", "byte_len", "hex", "text"]
            )
            for idx, rec in enumerate(records):
                ts_iso = datetime.fromtimestamp(rec.timestamp_s).isoformat(
                    timespec="milliseconds"
                )
                ts_ms = format_timestamp_ms(rec.timestamp_s, with_date=False)
                hex_text = format_hex(rec.raw_bytes)
                if rec.direction == "TX":
                    decoded_text = format_smart_text_bytes(
                        rec.raw_bytes, encoding=encoding
                    ).rstrip("\r\n")
                else:
                    is_last_rx = idx == last_rx_idx
                    decoded_text = rx_formatter.feed(
                        rec.raw_bytes, final=is_last_rx
                    ).rstrip("\r\n")
                writer.writerow(
                    [
                        ts_iso,
                        ts_ms,
                        _sanitize_csv_cell(rec.direction),
                        len(rec.raw_bytes),
                        hex_text,
                        _sanitize_csv_cell(decoded_text),
                    ]
                )
                count += 1
            fp.flush()
        os.replace(tmp_path, file_path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
    return count


def save_waveform_csv(
    path: str | Path,
    samples: Sequence[SensorSample],
    channel_names: Tuple[str, str, str, str] = DEFAULT_CHANNEL_NAMES,
) -> int:
    """
    保存波形采样记录到 .csv（UTF-8-SIG，含 # 元数据注释头 + elapsed_s 列 + 公式注入防护 + 原子写入），返回写入点数。
    """
    file_path = _ensure_parent_dir(path)
    tmp_path = file_path.with_name(f".{file_path.name}.{os.getpid()}.tmp")
    ch_names = _normalize_channel_names(channel_names)

    has_explicit_elapsed = len(samples) > 1 and any(s.elapsed_s > 0.0 for s in samples)
    base_elapsed = samples[0].elapsed_s if samples else 0.0
    base_ts = samples[0].timestamp_s if samples else 0.0

    count = 0
    try:
        with tmp_path.open("w", encoding="utf-8-sig", newline="") as fp:
            # 写入 # 元数据头，Excel 可直接查看，load_waveform_csv 可完整还原通道名
            fp.write("# L1-PC-024 Waveform Recording v1.0\n")
            fp.write(f"# created_at={datetime.now().isoformat(timespec='seconds')}\n")
            fp.write(f"# sample_count={len(samples)}\n")
            fp.write(
                f"# channels={json.dumps(list(ch_names), ensure_ascii=False)}\n"
            )

            writer = csv.writer(fp)
            writer.writerow(
                [
                    "index",
                    "timestamp_s",
                    "elapsed_s",
                    "seq",
                    "source",
                    _sanitize_csv_cell(ch_names[0]),
                    _sanitize_csv_cell(ch_names[1]),
                    _sanitize_csv_cell(ch_names[2]),
                    _sanitize_csv_cell(ch_names[3]),
                ]
            )

            for idx, sample in enumerate(samples):
                if has_explicit_elapsed:
                    elapsed = max(0.0, float(sample.elapsed_s) - float(base_elapsed))
                else:
                    elapsed = max(0.0, float(sample.timestamp_s) - float(base_ts))

                c1, c2, c3, c4 = sample.channels
                writer.writerow(
                    [
                        idx,
                        f"{float(sample.timestamp_s):.6f}",
                        f"{elapsed:.6f}",
                        "" if sample.seq is None else int(sample.seq),
                        _sanitize_csv_cell(str(sample.source)),
                        f"{float(c1):.6g}",
                        f"{float(c2):.6g}",
                        f"{float(c3):.6g}",
                        f"{float(c4):.6g}",
                    ]
                )
                count += 1
            fp.flush()
        os.replace(tmp_path, file_path)
    except Exception:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass
        raise
    return count


def load_waveform_csv(
    path: str | Path,
) -> Tuple[List[SensorSample], Tuple[str, str, str, str]]:
    """
    从波形 .csv 加载所有 SensorSample（source='playback'）及 4 通道名称元组。
    """
    file_path = Path(path)
    meta_channels: Optional[Tuple[str, str, str, str]] = None
    data_lines: List[str] = []

    with file_path.open("r", encoding="utf-8-sig", newline="") as fp:
        for raw_line in fp:
            stripped = raw_line.strip()
            if not stripped:
                continue
            if stripped.startswith("#"):
                # 解析元数据中的通道名定义
                meta_body = stripped[1:].strip()
                if meta_body.lower().startswith("channels="):
                    val_str = meta_body.split("=", 1)[1].strip()
                    try:
                        parsed = json.loads(val_str)
                        if isinstance(parsed, list) and parsed:
                            meta_channels = _normalize_channel_names(parsed)
                    except json.JSONDecodeError:
                        parts = [p.strip() for p in val_str.split(",") if p.strip()]
                        if parts:
                            meta_channels = _normalize_channel_names(parts)
                continue
            data_lines.append(raw_line)

    if not data_lines:
        return [], (meta_channels or DEFAULT_CHANNEL_NAMES)

    reader = csv.reader(data_lines)
    header = next(reader, None)
    if not header:
        return [], (meta_channels or DEFAULT_CHANNEL_NAMES)

    lower_header = [col.strip().lower() for col in header]

    def _find_col(name: str) -> Optional[int]:
        try:
            return lower_header.index(name)
        except ValueError:
            return None

    ts_idx = _find_col("timestamp_s")
    elapsed_idx = _find_col("elapsed_s")
    seq_idx = _find_col("seq")
    source_idx = _find_col("source")

    # 确定 4 个数据列的索引位置
    if source_idx is not None and len(header) >= source_idx + 5:
        ch_indices = [source_idx + 1, source_idx + 2, source_idx + 3, source_idx + 4]
    elif elapsed_idx is not None and len(header) >= elapsed_idx + 5:
        ch_indices = [elapsed_idx + 1, elapsed_idx + 2, elapsed_idx + 3, elapsed_idx + 4]
    elif len(header) >= 4:
        ch_indices = [len(header) - 4, len(header) - 3, len(header) - 2, len(header) - 1]
    else:
        raise ValueError(f"波形 CSV 列数不足（至少需要 4 个通道列）：{header}")

    if meta_channels is not None:
        channel_names = meta_channels
    else:
        header_ch_names = [_unsanitize_csv_cell(header[i].strip()) for i in ch_indices]
        channel_names = _normalize_channel_names(header_ch_names)

    samples: List[SensorSample] = []
    for row in reader:
        if not row or len(row) <= max(ch_indices):
            continue
        try:
            vals = [float(row[i].strip()) for i in ch_indices]
            if not all(math.isfinite(v) for v in vals):
                continue

            ts_val = (
                float(row[ts_idx].strip())
                if ts_idx is not None and ts_idx < len(row) and row[ts_idx].strip()
                else 0.0
            )
            el_val = (
                float(row[elapsed_idx].strip())
                if elapsed_idx is not None
                and elapsed_idx < len(row)
                and row[elapsed_idx].strip()
                else 0.0
            )
            if not math.isfinite(ts_val) or not math.isfinite(el_val):
                continue
            seq_val: Optional[int] = None
            if seq_idx is not None and seq_idx < len(row) and row[seq_idx].strip():
                seq_val = int(row[seq_idx].strip())
        except ValueError:
            continue

        samples.append(
            SensorSample(
                timestamp_s=ts_val,
                channels=(vals[0], vals[1], vals[2], vals[3]),
                seq=seq_val,
                source="playback",
                elapsed_s=max(0.0, el_val),
            )
        )

    # 若加载文件未提供有效 elapsed_s，尝试用 timestamp_s 推导相对时长
    if len(samples) > 1 and all(s.elapsed_s == 0.0 for s in samples):
        base_ts = samples[0].timestamp_s
        if samples[-1].timestamp_s > base_ts:
            samples = [
                SensorSample(
                    timestamp_s=s.timestamp_s,
                    channels=s.channels,
                    seq=s.seq,
                    source="playback",
                    elapsed_s=max(0.0, s.timestamp_s - base_ts),
                )
                for s in samples
            ]

    return samples, channel_names


class WaveformPlayback:
    """
    波形回放状态机（支持 0.25x ~ 4.0x 倍速、暂停、停止、进度条双向拖拽）。

    设计说明：
    - 内部维护单调非递减的 elapsed_s 时间轴；
    - UI 定时器每次调用 advance(dt_s) 按 dt_s * speed 推进回放时钟并返回新跨越的样本列表；
    - 用户拖拽进度条调用 seek_ratio() / seek_index() 后，可立即通过 get_window_at_current()
      获取当前时刻的示波器历史窗口用于即时重绘。
    """

    def __init__(self) -> None:
        self._samples: List[SensorSample] = []
        self._channel_names: Tuple[str, str, str, str] = DEFAULT_CHANNEL_NAMES
        self._is_playing: bool = False
        self._speed: float = 1.0
        self._current_index: int = 0
        self._emitted_cursor: int = 0
        self._current_time_s: float = 0.0
        self._total_duration_s: float = 0.0

    def load(self, path: str | Path) -> Tuple[int, float, Tuple[str, str, str, str]]:
        """加载波形 CSV 文件并重置到起点 0；返回 (总样本数, 总时长秒, 通道名元组)。"""
        samples, ch_names = load_waveform_csv(path)
        total, duration = self.load_samples(samples, channel_names=ch_names)
        return total, duration, self._channel_names

    def load_samples(
        self,
        samples: Sequence[SensorSample],
        channel_names: Tuple[str, str, str, str] = DEFAULT_CHANNEL_NAMES,
    ) -> Tuple[int, float]:
        """直接从内存样本序列加载回放数据，规范化 elapsed_s 时间轴并返回 (总样本数, 总时长秒)。"""
        self._channel_names = _normalize_channel_names(channel_names)
        self._is_playing = False
        self._current_index = 0
        self._emitted_cursor = 0
        self._current_time_s = 0.0

        if not samples:
            self._samples = []
            self._total_duration_s = 0.0
            return 0, 0.0

        has_elapsed = len(samples) > 1 and any(s.elapsed_s > 0.0 for s in samples)
        base_elapsed = samples[0].elapsed_s
        base_ts = samples[0].timestamp_s
        has_ts_span = len(samples) > 1 and (samples[-1].timestamp_s > base_ts)

        normalized: List[SensorSample] = []
        prev_el = 0.0
        for idx, s in enumerate(samples):
            if has_elapsed:
                el = max(prev_el, float(s.elapsed_s) - float(base_elapsed))
            elif has_ts_span:
                el = max(prev_el, float(s.timestamp_s) - float(base_ts))
            elif len(samples) > 1:
                # 兜底：若导入样本既无 elapsed_s 也无时间戳跨度，按 50Hz（20ms）构造均匀时间轴
                el = idx * 0.02
            else:
                el = 0.0
            prev_el = el
            normalized.append(
                SensorSample(
                    timestamp_s=s.timestamp_s,
                    channels=s.channels,
                    seq=s.seq,
                    source="playback",
                    elapsed_s=el,
                )
            )

        self._samples = normalized
        self._total_duration_s = normalized[-1].elapsed_s
        return len(self._samples), self._total_duration_s

    @property
    def is_loaded(self) -> bool:
        return len(self._samples) > 0

    @property
    def is_playing(self) -> bool:
        return self._is_playing

    @property
    def speed(self) -> float:
        return self._speed

    @property
    def total_samples(self) -> int:
        return len(self._samples)

    @property
    def total_duration_s(self) -> float:
        return self._total_duration_s

    @property
    def current_index(self) -> int:
        return self._current_index

    @property
    def current_time_s(self) -> float:
        return self._current_time_s

    @property
    def progress_ratio(self) -> float:
        if len(self._samples) <= 1:
            return 0.0
        return self._current_index / (len(self._samples) - 1)

    @property
    def channel_names(self) -> Tuple[str, str, str, str]:
        return self._channel_names

    def play(self) -> None:
        """开始或恢复回放；若当前已停在末尾，则自动归零重放。"""
        if not self._samples:
            self._is_playing = False
            return
        if self._emitted_cursor >= len(self._samples):
            self._current_index = 0
            self._emitted_cursor = 0
            self._current_time_s = 0.0
        self._is_playing = True

    def pause(self) -> None:
        """暂停回放并保持当前位置。"""
        self._is_playing = False

    def stop(self) -> None:
        """停止回放并复位到起点 0。"""
        self._is_playing = False
        self._current_index = 0
        self._emitted_cursor = 0
        self._current_time_s = 0.0

    def set_speed(self, speed: float) -> None:
        """设置回放倍速，自动限幅到 0.25x .. 4.0x。"""
        self._speed = max(0.25, min(4.0, float(speed)))

    def seek_index(self, index: int) -> int:
        """按样本下标定位回放指针，返回限幅后的实际下标。"""
        if not self._samples:
            self._current_index = 0
            self._emitted_cursor = 0
            self._current_time_s = 0.0
            return 0

        clamped = max(0, min(len(self._samples) - 1, int(index)))
        self._current_index = clamped
        self._current_time_s = self._samples[clamped].elapsed_s
        # seek 后 UI 会立即用 get_window_at_current() 重绘到 clamped，因此下次 advance 从 clamped+1 开始
        self._emitted_cursor = clamped + 1
        return clamped

    def seek_ratio(self, ratio: float) -> int:
        """按 0.0..1.0 进度比例定位回放指针，返回定位后的样本下标。"""
        if not self._samples:
            return self.seek_index(0)
        clamped_ratio = max(0.0, min(1.0, float(ratio)))
        target = int(round(clamped_ratio * (len(self._samples) - 1)))
        return self.seek_index(target)

    def advance(self, dt_s: float) -> List[SensorSample]:
        """按 dt_s * speed 推进回放时钟，返回新跨越的样本列表；到达末尾自动暂停。"""
        if not self._is_playing or not self._samples or dt_s <= 0.0:
            return []

        if self._emitted_cursor >= len(self._samples):
            self._is_playing = False
            self._current_index = len(self._samples) - 1
            self._current_time_s = self._total_duration_s
            return []

        self._current_time_s += float(dt_s) * self._speed
        emitted: List[SensorSample] = []

        total = len(self._samples)
        while (
            self._emitted_cursor < total
            and self._samples[self._emitted_cursor].elapsed_s <= self._current_time_s + 1e-9
        ):
            emitted.append(self._samples[self._emitted_cursor])
            self._current_index = self._emitted_cursor
            self._emitted_cursor += 1

        if self._emitted_cursor >= total:
            self._current_index = total - 1
            self._current_time_s = self._total_duration_s
            self._is_playing = False

        return emitted

    def get_window_at_current(self, max_points: int = 500) -> List[SensorSample]:
        """返回以 current_index 为右端点（含）的最多 max_points 个历史样本，供拖拽进度条即时重绘。"""
        if not self._samples:
            return []
        limit = max(1, int(max_points))
        end = min(len(self._samples), self._current_index + 1)
        start = max(0, end - limit)
        return list(self._samples[start:end])

    def get_all_samples(self) -> List[SensorSample]:
        """返回当前已加载的全部回放样本浅拷贝列表（供回放模式下另存全量波形 CSV 使用）。"""
        return list(self._samples)


class StreamingWaveformRecorder:
    """
    流式波形落盘录制器（边采集边写入磁盘，支持任意长时间录制而无内存上限）。

    输出格式与 `save_waveform_csv()` 100% 一致（UTF-8-SIG + `# L1-PC-024 Waveform Recording v1.0`
    + `# channels=...` + 公式注入防护表头 + 9 列数据），录制的任意文件均可直接被
    `load_waveform_csv()` 与 `WaveformPlayback` 无损加载回放。
    内部使用可重入锁保证线程安全，支持按样本数/时间间隔双触发周期 flush 与幂等 `stop()`。
    """

    def __init__(self, flush_every: int = 50, flush_interval_s: float = 0.5) -> None:
        self._flush_every: int = max(1, int(flush_every))
        self._flush_interval_s: float = max(0.0, float(flush_interval_s))
        self._lock: threading.RLock = threading.RLock()

        self._fp: Optional[TextIO] = None
        self._writer: Optional[Any] = None
        self._file_path: Optional[Path] = None
        self._channel_names: Tuple[str, str, str, str] = DEFAULT_CHANNEL_NAMES
        self._is_recording: bool = False
        self._record_count: int = 0
        self._pending_since_flush: int = 0
        self._start_mono: float = 0.0
        self._last_flush_mono: float = 0.0
        self._last_elapsed_s: float = 0.0

        self._base_ts: Optional[float] = None
        self._base_elapsed: Optional[float] = None
        self._last_written_elapsed: float = 0.0

    @property
    def is_recording(self) -> bool:
        with self._lock:
            return self._is_recording

    @property
    def record_count(self) -> int:
        with self._lock:
            return self._record_count

    @property
    def file_path(self) -> Optional[Path]:
        with self._lock:
            return self._file_path

    @property
    def elapsed_s(self) -> float:
        with self._lock:
            if self._is_recording:
                return max(0.0, time.monotonic() - self._start_mono)
            return self._last_elapsed_s

    def start(
        self,
        path: str | Path,
        channel_names: Tuple[str, str, str, str] = DEFAULT_CHANNEL_NAMES,
    ) -> Path:
        """创建目标 CSV 文件并写入标准元数据与表头，开始流式录制；返回最终文件路径。"""
        with self._lock:
            if self._is_recording:
                self.stop()

            file_path = _ensure_parent_dir(path)
            ch_names = _normalize_channel_names(channel_names)
            fp = file_path.open("w", encoding="utf-8-sig", newline="")
            try:
                fp.write("# L1-PC-024 Waveform Recording v1.0\n")
                fp.write(f"# created_at={datetime.now().isoformat(timespec='seconds')}\n")
                fp.write("# mode=streaming\n")
                fp.write(
                    f"# channels={json.dumps(list(ch_names), ensure_ascii=False)}\n"
                )
                writer = csv.writer(fp)
                writer.writerow(
                    [
                        "index",
                        "timestamp_s",
                        "elapsed_s",
                        "seq",
                        "source",
                        _sanitize_csv_cell(ch_names[0]),
                        _sanitize_csv_cell(ch_names[1]),
                        _sanitize_csv_cell(ch_names[2]),
                        _sanitize_csv_cell(ch_names[3]),
                    ]
                )
                fp.flush()
            except Exception:
                try:
                    fp.close()
                except Exception:
                    pass
                raise

            now_mono = time.monotonic()
            self._fp = fp
            self._writer = writer
            self._file_path = file_path
            self._channel_names = ch_names
            self._is_recording = True
            self._record_count = 0
            self._pending_since_flush = 0
            self._start_mono = now_mono
            self._last_flush_mono = now_mono
            self._last_elapsed_s = 0.0
            self._base_ts = None
            self._base_elapsed = None
            self._last_written_elapsed = 0.0
            return file_path

    def _write_sample_locked(self, sample: SensorSample) -> None:
        assert self._writer is not None
        ts_val = float(sample.timestamp_s)
        sample_elapsed = float(sample.elapsed_s)

        if self._record_count == 0:
            self._base_ts = ts_val
            self._base_elapsed = sample_elapsed
            row_elapsed = 0.0
        else:
            assert self._base_ts is not None
            assert self._base_elapsed is not None
            if sample_elapsed > self._base_elapsed:
                row_elapsed = max(
                    self._last_written_elapsed,
                    sample_elapsed - self._base_elapsed,
                )
            elif ts_val >= self._base_ts:
                row_elapsed = max(
                    self._last_written_elapsed,
                    ts_val - self._base_ts,
                )
            else:
                row_elapsed = self._last_written_elapsed
        self._last_written_elapsed = row_elapsed

        c1, c2, c3, c4 = sample.channels
        self._writer.writerow(
            [
                self._record_count,
                f"{ts_val:.6f}",
                f"{row_elapsed:.6f}",
                "" if sample.seq is None else int(sample.seq),
                _sanitize_csv_cell(str(sample.source)),
                f"{float(c1):.6g}",
                f"{float(c2):.6g}",
                f"{float(c3):.6g}",
                f"{float(c4):.6g}",
            ]
        )
        self._record_count += 1
        self._pending_since_flush += 1

    def _maybe_flush_locked(self) -> None:
        if self._fp is None or self._pending_since_flush <= 0:
            return
        now_mono = time.monotonic()
        if (
            self._pending_since_flush >= self._flush_every
            or (now_mono - self._last_flush_mono) >= self._flush_interval_s
        ):
            self._fp.flush()
            self._pending_since_flush = 0
            self._last_flush_mono = now_mono

    def write_sample(self, sample: SensorSample) -> None:
        """线程安全写入单个波形采样点；未处于录制状态时静默忽略。"""
        with self._lock:
            if not self._is_recording or self._fp is None or self._writer is None:
                return
            self._write_sample_locked(sample)
            self._maybe_flush_locked()

    def write_samples(self, samples: Sequence[SensorSample]) -> int:
        """线程安全批量写入波形采样点，返回实际写入条数。"""
        if not samples:
            return 0
        with self._lock:
            if not self._is_recording or self._fp is None or self._writer is None:
                return 0
            written = 0
            for sample in samples:
                self._write_sample_locked(sample)
                written += 1
            self._maybe_flush_locked()
            return written

    def stop(self) -> Tuple[Optional[Path], int]:
        """刷新并安全关闭当前录制文件，返回 (文件路径, 写入点数)；重复调用幂等安全。"""
        with self._lock:
            if not self._is_recording:
                return None, 0

            fp = self._fp
            saved_path = self._file_path
            saved_count = self._record_count
            self._is_recording = False
            self._fp = None
            self._writer = None
            self._pending_since_flush = 0
            self._last_elapsed_s = max(0.0, time.monotonic() - self._start_mono)

            if fp is not None:
                try:
                    fp.flush()
                finally:
                    fp.close()

            return saved_path, saved_count
