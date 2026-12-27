"""
L1-PC-024《串口调试助手上位机》编解码、严格 HEX 校验与波特率失配检测模块。

本模块集中承担 3 项官方核心避坑防线：
- 【官方避坑2 — 波特率失配乱码检测】：BaudMismatchDetector 通过滑动窗口统计乱码符
  (U+FFFD)、不可打印控制字节占比以及连续帧同步错误次数，自动给出波特率排查告警。
- 【官方避坑4 — UTF-8/GBK 中文跨包拆字防乱码】：IncrementalTextDecoder 基于标准库
  codecs.getincrementaldecoder 维护跨分包状态，避免一个 2~3 字节汉字被 USB 串口
  拆成两包后产生 '' 乱码；decode_bytes 配合 raw_bytes 支持随时无损切换编码。
- 【官方避坑5 — HEX/文本模式防混淆】：validate_hex_string / parse_hex_string 采用
  严格正则校验，拒绝奇数位或非法字符并给出精确到字符位置的中文提示。
"""

from __future__ import annotations

import codecs
import re
import time
from datetime import datetime
from typing import Optional, Tuple

from core.esp32_support import strip_ansi_bytes
from core.models import BaudWarning, ProtocolMode, TextEncoding

# HEX 解析使用的预编译正则表达式
# 允许空格、换行、制表符、逗号、短横线作为字节分隔符
_TOKEN_RE = re.compile(r"[^\s,\-]+")
_HEX_ONLY_RE = re.compile(r"^[0-9a-fA-F]+$")
_NON_HEX_CHAR_RE = re.compile(r"[^0-9a-fA-F]")
_EVEN_HEX_RE = re.compile(r"^(?:[0-9a-fA-F]{2})+$")


class HexValidationError(ValueError):
    """HEX 输入校验失败时抛出的结构化异常，携带中文提示、非法片段及字符位置。"""

    def __init__(
        self,
        message_zh: str,
        invalid_token: str = "",
        position: int = -1,
    ) -> None:
        super().__init__(message_zh)
        self.message_zh: str = message_zh
        self.invalid_token: str = invalid_token
        self.position: int = position


def _normalize_encoding(encoding: TextEncoding | str) -> TextEncoding:
    """将 TextEncoding 或编码名字符串统一规范为 TextEncoding 枚举。"""
    if isinstance(encoding, TextEncoding):
        return encoding
    lowered = str(encoding).strip().lower()
    if lowered in ("utf-8", "utf8"):
        return TextEncoding.UTF8
    if lowered in ("gbk", "gb2312", "gb18030"):
        return TextEncoding.GBK
    raise ValueError(f"不支持的文本编码：{encoding!r}（仅支持 UTF-8 或 GBK）")


def format_hex(data: bytes, uppercase: bool = True, sep: str = " ") -> str:
    """将原始 bytes 无损格式化为如 'AA 55 01 02' 的十六进制字符串。"""
    if not data:
        return ""
    raw = bytes(data)
    # 单字符或空分隔符走 Python 底层 C 实现的 bytes.hex()，高速流下性能提升显著
    if sep == "":
        text = raw.hex()
        return text.upper() if uppercase else text
    if len(sep) == 1:
        text = raw.hex(sep)
        return text.upper() if uppercase else text
    fmt = "{:02X}" if uppercase else "{:02x}"
    return sep.join(fmt.format(b) for b in raw)


def parse_hex_string(text: str) -> bytes:
    """
    严格解析用户输入的 HEX 字符串为 bytes；不合法时抛出 HexValidationError。

    合法格式示例：
    - 空格/换行/逗号/短横线分隔：'AA 55 01 02'、'AA,55,01'、'AA-55-01'
    - 带 0x/0X 前缀：'0xAA 0x55 0X01'
    - 连续偶数位十六进制串：'AA550102'

    【官方避坑5】：
    严禁对奇数位（如 'AA 5'）或非法字符（如 'AA ZZ'）做静默容错，必须明确拦截并提示位置，
    避免把错误字节发往单片机引发误动作。
    """
    if not isinstance(text, str) or not text.strip():
        raise HexValidationError(
            "HEX 输入不能为空，请输入偶数位十六进制字节（示例：AA 55 01 02）",
            invalid_token="",
            position=0,
        )

    matches = list(_TOKEN_RE.finditer(text))
    if not matches:
        raise HexValidationError(
            "未检测到有效十六进制字节（当前仅包含分隔符）",
            invalid_token=text.strip(),
            position=0,
        )

    output = bytearray()
    for m in matches:
        token = m.group(0)
        pos = m.start()
        body = token
        body_offset = pos

        if token.startswith(("0x", "0X")):
            body = token[2:]
            body_offset = pos + 2
            if not body:
                raise HexValidationError(
                    f"第 {pos + 1} 位存在不完整的十六进制前缀 '{token}'，请在 0x 后补齐两位数字（如 0xAA）",
                    invalid_token=token,
                    position=pos,
                )

        if not _HEX_ONLY_RE.match(body):
            bad_match = _NON_HEX_CHAR_RE.search(body)
            assert bad_match is not None
            bad_char = bad_match.group(0)
            bad_pos = body_offset + bad_match.start()
            raise HexValidationError(
                f"第 {bad_pos + 1} 位字符 '{bad_char}' 不是合法十六进制字符（仅允许 0-9、A-F、a-f），非法片段：'{token}'",
                invalid_token=token,
                position=bad_pos,
            )

        if len(body) % 2 != 0:
            raise HexValidationError(
                f"第 {pos + 1} 位片段 '{token}' 长度为奇数（{len(body)} 位），HEX 必须按每字节 2 位对齐（例如将 '5' 写为 '05'）",
                invalid_token=token,
                position=pos,
            )

        if not _EVEN_HEX_RE.fullmatch(body):
            raise HexValidationError(
                f"第 {pos + 1} 位片段 '{token}' 不符合十六进制字节格式",
                invalid_token=token,
                position=pos,
            )

        output.extend(bytes.fromhex(body))

    return bytes(output)


def validate_hex_string(text: str) -> Tuple[bool, str]:
    """
    严格校验用户输入 HEX 字符串（允许空格/换行/制表符/逗号/短横线分隔，
    支持每字节可选 0x/0X 前缀，或无分隔偶数长度十六进制串）。
    返回 (True, "") 或 (False, 友好中文错误原因)。
    """
    try:
        parse_hex_string(text)
        return True, ""
    except HexValidationError as exc:
        return False, exc.message_zh


def decode_bytes(data: bytes, encoding: TextEncoding = TextEncoding.UTF8) -> str:
    """无状态安全解码（errors='replace'），用于 UTF-8/GBK 历史日志无损重渲染。"""
    if not data:
        return ""
    enc = _normalize_encoding(encoding)
    return bytes(data).decode(enc.value, errors="replace")


def encode_text(
    text: str,
    encoding: TextEncoding = TextEncoding.UTF8,
    append_crlf: bool = False,
) -> bytes:
    """
    将发送区文本按指定编码转为 bytes；
    若 GBK 遇到不可编码字符（如 Emoji 或特殊生僻符号）则抛出带中文提示的 ValueError。
    """
    enc = _normalize_encoding(encoding)
    payload_text = f"{text}\r\n" if append_crlf else text
    try:
        return payload_text.encode(enc.value, errors="strict")
    except UnicodeEncodeError as exc:
        bad_segment = exc.object[exc.start : exc.end]
        raise ValueError(
            f"当前发送编码 {enc.value.upper()} 无法编码字符 {bad_segment!r}（第 {exc.start + 1} 位），"
            "请切换为 UTF-8 编码或删除该字符后重试"
        ) from exc


def format_timestamp_ms(timestamp_s: float, with_date: bool = False) -> str:
    """格式化毫秒级时间戳，如 '14:23:05.128' 或 '2026-11-21 14:23:05.128'。"""
    dt = datetime.fromtimestamp(timestamp_s)
    ms = dt.microsecond // 1000
    if with_date:
        return f"{dt:%Y-%m-%d %H:%M:%S}.{ms:03d}"
    return f"{dt:%H:%M:%S}.{ms:03d}"


class IncrementalTextDecoder:
    """
    跨分包有状态中文解码器（【官方避坑4】防跨包拆字乱码）。

    原理说明（适合大一答辩讲解）：
    UTF-8 中一个中文汉字占 3 字节（如 '中' = E4 B8 AD），GBK 中占 2 字节（D6 D0）。
    USB 转串口芯片在高速传输时可能把前 2 字节放在第 1 次 read()、最后 1 字节放在第 2 次 read()。
    如果每次单独调用 chunk.decode('utf-8', 'replace')，就会得到 3 个 ''；
    使用 codecs.getincrementaldecoder 后，解码器会把未凑齐的半个汉字暂存到内部状态，
    等下一包的剩余字节到达后自动拼回完整的 '中'。
    """

    def __init__(self, encoding: TextEncoding = TextEncoding.UTF8) -> None:
        self._encoding: TextEncoding = _normalize_encoding(encoding)
        self._decoder = codecs.getincrementaldecoder(self._encoding.value)("replace")

    @property
    def encoding(self) -> TextEncoding:
        return self._encoding

    def set_encoding(self, encoding: TextEncoding) -> None:
        """切换解码编码（UTF-8 / GBK）并重置内部未完成字节缓存。"""
        self._encoding = _normalize_encoding(encoding)
        self._decoder = codecs.getincrementaldecoder(self._encoding.value)("replace")

    def feed(self, chunk: bytes) -> str:
        """喂入新到达的一段原始字节，返回本次可完整输出的字符串。"""
        if not chunk:
            return ""
        return self._decoder.decode(bytes(chunk), final=False)

    def reset(self) -> None:
        """清空尚未凑齐的多字节字符残留状态（通常在重连或清屏时调用）。"""
        self._decoder.reset()


def is_non_printable_control_byte(byte_val: int) -> bool:
    """判断单个字节是否属于不可打印控制字节（保留常见文本空白 \\t、\\n、\\r）。"""
    return (byte_val < 0x20 and byte_val not in (0x09, 0x0A, 0x0D)) or byte_val == 0x7F


class BaudMismatchDetector:
    """
    波特率失配启发式检测器（【官方避坑2】）。

    监测逻辑：
    1. 若收到有效协议帧（valid_frames_delta > 0），说明链路同步正常，立即清零滑动窗口与错误计数；
    2. 若在 BINARY / AUTO 模式下连续累积 sync_errors >= sync_error_threshold 且 0 有效帧，
       判定帧头持续失锁，触发波特率告警；
    3. 若在 TEXT_CSV / AUTO 模式下滑动窗口内累积 >= min_bytes 字节且无有效帧，
       当解码乱码符 '\\ufffd' 占比 >= garble_threshold，或非打印控制字节占比 >= control_threshold 时，
       触发波特率告警；
    4. 告警带有 cooldown_s 冷却时间，避免告警条反复弹窗刷屏。
    """

    def __init__(
        self,
        window_bytes: int = 256,
        min_bytes: int = 32,
        garble_threshold: float = 0.25,
        control_threshold: float = 0.35,
        sync_error_threshold: int = 16,
        cooldown_s: float = 3.0,
    ) -> None:
        self._window_bytes: int = max(32, int(window_bytes))
        self._min_bytes: int = max(1, int(min_bytes))
        self._garble_threshold: float = float(garble_threshold)
        self._control_threshold: float = float(control_threshold)
        self._sync_error_threshold: int = max(1, int(sync_error_threshold))
        self._cooldown_s: float = max(0.0, float(cooldown_s))

        self._window: bytearray = bytearray()
        self._window_sliced: bool = False
        self._consecutive_sync_errors: int = 0
        self._last_warning_s: Optional[float] = None

    def _compute_ratios(self, data: bytes, encoding: TextEncoding) -> Tuple[float, float]:
        """计算窗口内 (文本解码乱码占比, 非打印控制字节占比)，剔除合法 ESP-IDF ANSI 颜色转义序列以免误报。"""
        if not data:
            return 0.0, 0.0

        clean_data = strip_ansi_bytes(data)
        if not clean_data:
            return 0.0, 0.0

        control_count = sum(1 for b in clean_data if is_non_printable_control_byte(b))
        control_ratio = control_count / len(clean_data)

        sample = clean_data
        # 若滑动窗口发生过头部裁剪且为 UTF-8，跳过开头最多 3 个孤立续字节，避免把正常汉字误判为乱码
        if self._window_sliced and encoding == TextEncoding.UTF8 and len(sample) > 8:
            skip = 0
            while skip < 3 and skip < len(sample) and 0x80 <= sample[skip] <= 0xBF:
                skip += 1
            if 0 < skip < len(sample) and (sample[skip] < 0x80 or sample[skip] >= 0xC2):
                sample = sample[skip:]

        decoded = sample.decode(encoding.value, errors="replace")
        garble_ratio = decoded.count("\ufffd") / max(1, len(decoded))
        return garble_ratio, control_ratio

    def inspect(
        self,
        chunk: bytes,
        *,
        protocol_mode: ProtocolMode,
        encoding: TextEncoding,
        valid_frames_delta: int,
        sync_errors_delta: int,
        now_s: Optional[float] = None,
    ) -> Optional[BaudWarning]:
        """喂入新收到的数据块与本轮解析增量；命中异常且不在冷却期时返回 BaudWarning，否则返回 None。"""
        ts = time.time() if now_s is None else float(now_s)

        # 只要解析出至少 1 帧有效协议数据，说明波特率与帧同步健康，清空异常累计
        if valid_frames_delta > 0:
            self._consecutive_sync_errors = 0
            self._window.clear()
            self._window_sliced = False
            return None

        if sync_errors_delta > 0:
            self._consecutive_sync_errors += sync_errors_delta

        if chunk:
            self._window.extend(chunk)
            if len(self._window) > self._window_bytes:
                del self._window[: len(self._window) - self._window_bytes]
                self._window_sliced = True

        # 冷却期内不重复触发告警
        if self._last_warning_s is not None and (ts - self._last_warning_s) < self._cooldown_s:
            return None

        enc = _normalize_encoding(encoding)
        window_bytes = bytes(self._window)
        garble_ratio, control_ratio = self._compute_ratios(window_bytes, enc)

        # 条件 1：二进制/自动模式下连续帧同步失败且零有效帧
        if (
            protocol_mode in (ProtocolMode.BINARY, ProtocolMode.AUTO)
            and self._consecutive_sync_errors >= self._sync_error_threshold
        ):
            err_count = self._consecutive_sync_errors
            reported_ratio = max(garble_ratio, control_ratio)
            if reported_ratio == 0.0:
                reported_ratio = min(1.0, err_count / max(1, len(window_bytes)))
            self._last_warning_s = ts
            self._consecutive_sync_errors = 0
            self._window.clear()
            self._window_sliced = False
            return BaudWarning(
                timestamp_s=ts,
                reason_zh=(
                    f"疑似波特率不匹配：连续检测到 {err_count} 次帧同步失败且未解析到有效帧，"
                    "请核对上位机与下位机波特率是否一致。"
                ),
                garble_ratio=round(reported_ratio, 4),
            )

        # 条件 2：文本/自动模式下滑动窗口出现高比例解码乱码或非打印控制字节
        if (
            protocol_mode in (ProtocolMode.TEXT_CSV, ProtocolMode.AUTO)
            and len(window_bytes) >= self._min_bytes
        ):
            if garble_ratio >= self._garble_threshold:
                self._last_warning_s = ts
                self._consecutive_sync_errors = 0
                self._window.clear()
                self._window_sliced = False
                return BaudWarning(
                    timestamp_s=ts,
                    reason_zh=(
                        f"疑似波特率不匹配或编码错误：最近 {len(window_bytes)} 字节中乱码占比达 "
                        f"{garble_ratio * 100:.1f}%，请检查波特率（9600/74880/115200/921600）或 UTF-8/GBK 设置。"
                    ),
                    garble_ratio=round(garble_ratio, 4),
                )

            if control_ratio >= self._control_threshold:
                self._last_warning_s = ts
                self._consecutive_sync_errors = 0
                self._window.clear()
                self._window_sliced = False
                return BaudWarning(
                    timestamp_s=ts,
                    reason_zh=(
                        f"疑似波特率不匹配：最近 {len(window_bytes)} 字节中不可打印控制字节占比达 "
                        f"{control_ratio * 100:.1f}% 且未识别到有效协议帧，请核对波特率与数据位配置。"
                    ),
                    garble_ratio=round(control_ratio, 4),
                )

        return None

    def reset(self) -> None:
        """重置滑动窗口、错误计数与冷却状态。"""
        self._window.clear()
        self._window_sliced = False
        self._consecutive_sync_errors = 0
        self._last_warning_s = None
