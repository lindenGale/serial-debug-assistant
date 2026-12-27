"""
零硬件虚拟单片机闭环仿真传输层 (`VirtualMCUTransport`)。

严格实现 `PROTOCOL_AND_API.md` 第 5.4 / 5.6 节契约：
- 继承 `core.serial_manager.BaseTransport`，可无缝注册到 `SerialManager`（端口名 `VIRTUAL-MCU`）；
- 独立后台仿真线程生成 4 通道物理感实时波形（温度、电压、转速、自定义 PWM/方波）；
- 完整闭环解析 PC 下发的 `CMD_LED_CTRL (0x01)`、`CMD_PING (0x04)`、`CMD_SET_RATE (0x05)` 并立即回传回执；
- 支持 `"binary"` / `"csv"` / `"mixed"` 三种输出格式切换；
- 内置 CRC 错帧注入、序号跳变丢帧注入、乱码脉冲与波特率失配仿真，用于答辩演示与自动化压测。
"""

from __future__ import annotations

import math
import random
import struct
import threading
import time
from typing import Dict, Optional

from core.models import (
    FrameType,
    LedAction,
    LedMode,
    LedState,
    ProtocolMode,
    SerialConfig,
    SerialErrorKind,
    SerialOperationError,
)
from core.protocol import (
    ProtocolParser,
    build_led_state_frame,
    build_pong_frame,
    build_sensor_4ch_frame,
    build_text_log_frame,
)
from core.serial_manager import BaseTransport

_VALID_OUTPUT_MODES = ("binary", "csv", "mixed")
_MAX_RX_BUFFER_BYTES = 262144  # 256 KB 上限，防止无人读取时内存无限增长

# 专门设计的乱码字节模板：高字节非法 UTF-8/GBK 字节与不可打印控制字符交替排列，
# 可在 UTF-8 / GBK / AUTO 模式下同时触发高 \ufffd 占比与高控制字节占比；
# 同时混入合法类型/合法长度伪帧头 (AA 55 02 18, type=0x02, len=24<=240)
# 与非法类型/超长伪帧头 (AA 55 99 F9, type=0x99, len=249>240)，真实检验全场景伪帧头同步恢复。
_GARBLE_UNIT_BYTES = bytes(
    [
        0xFF, 0x01, 0xFE, 0x02, 0x80, 0x03, 0xF5, 0x04,
        0xAA, 0x55, 0x02, 0x18, 0xC0, 0x05, 0xC1, 0x06,
        0xAA, 0x55, 0x99, 0xF9, 0xFF, 0x0E, 0x80, 0x0F,
        0xF6, 0x10, 0xFE, 0x15, 0xC0, 0x19, 0xFF, 0x7F,
    ]
)


def _clamp_rate_hz(rate_hz: int) -> int:
    return max(1, min(1000, int(rate_hz)))


def _make_garble_bytes(num_bytes: int, rng: random.Random) -> bytes:
    """构造指定长度的仿真乱码字节块（同时触发文本乱码率、控制字符率与二进制 sync_errors）。"""
    n = max(1, int(num_bytes))
    out = bytearray()
    unit_len = len(_GARBLE_UNIT_BYTES)
    offset = rng.randrange(0, unit_len)
    while len(out) < n:
        remain = n - len(out)
        chunk = _GARBLE_UNIT_BYTES[offset:] + _GARBLE_UNIT_BYTES[:offset]
        out.extend(chunk[:remain])
        offset = (offset + 7) % unit_len
    return bytes(out)


class VirtualMCUTransport(BaseTransport):
    """零硬件虚拟单片机仿真传输层（闭环响应 LED/PING/SET_RATE + 实时 4 通道波形 + 故障注入）。"""

    def __init__(
        self,
        config: SerialConfig,
        *,
        sample_rate_hz: int = 50,
        output_mode: str = "binary",  # "binary" | "csv" | "mixed"
        baud_mismatch_sim: bool = False,
    ) -> None:
        normalized_mode = output_mode.strip().lower()
        if normalized_mode not in _VALID_OUTPUT_MODES:
            raise ValueError(
                f"不支持的输出模式 {output_mode!r}，可选值为 {_VALID_OUTPUT_MODES}"
            )

        self._config = config
        self._sample_rate_hz: int = _clamp_rate_hz(sample_rate_hz)
        self._output_mode: str = normalized_mode
        self._baud_mismatch_sim: bool = bool(baud_mismatch_sim)

        # 线程同步与缓冲
        self._state_lock = threading.RLock()
        self._cmd_lock = threading.Lock()
        self._rx_cond = threading.Condition(threading.Lock())
        self._rx_buf = bytearray()

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._is_open: bool = False

        # 下位机内部状态
        self._cmd_parser = ProtocolParser(mode=ProtocolMode.BINARY)
        self._rng = random.Random(2027024)
        self._start_mono: float = time.perf_counter()
        self._seq: int = 0
        self._mixed_tick: int = 0

        # LED 闭环状态
        self._led_on: bool = False
        self._led_mode: LedMode = LedMode.OFF
        self._blink_half_period_s: float = 0.25
        self._next_blink_at: float = 0.0
        self._led_heat_c: float = 0.0  # LED 点亮时微弱温升模拟

        # 故障注入待执行计数与统计
        self._pending_crc_errors: int = 0
        self._pending_frame_drops: int = 0
        self._tx_sensor_frames: int = 0
        self._rx_commands: int = 0
        self._injected_crc_errors: int = 0
        self._injected_drops: int = 0

    # ------------------------------------------------------------------
    # BaseTransport 抽象接口实现
    # ------------------------------------------------------------------

    @property
    def port_name(self) -> str:
        return self._config.port

    @property
    def is_open(self) -> bool:
        with self._state_lock:
            return self._is_open

    @property
    def in_waiting(self) -> int:
        with self._rx_cond:
            return len(self._rx_buf)

    def open(self) -> None:
        with self._state_lock:
            if self._is_open:
                return
            self._stop_event.clear()
            self._wake_event.clear()
            with self._rx_cond:
                self._rx_buf.clear()
            with self._cmd_lock:
                self._cmd_parser.reset()

            self._start_mono = time.perf_counter()
            self._is_open = True

            # 若开启前已排队待注入的 CRC 错帧，在打开后立即冲刷
            if self._pending_crc_errors > 0:
                pending = self._pending_crc_errors
                self._pending_crc_errors = 0
                self._emit_corrupted_crc_frames_locked(pending)

            # 非乱码且非纯 CSV 模式下发出一条友好的启动文本日志帧
            if not self._baud_mismatch_sim and self._output_mode in ("binary", "mixed"):
                startup_msg = (
                    f"[虚拟MCU] 已连接: {self._config.port} | "
                    f"采样率={self._sample_rate_hz}Hz | 模式={self._output_mode}"
                )
                self._push_rx_bytes(build_text_log_frame(startup_msg))

            self._thread = threading.Thread(
                target=self._generator_loop,
                name="virtual-mcu-sim",
                daemon=True,
            )
            self._thread.start()

    def close(self) -> None:
        thread_to_join: Optional[threading.Thread] = None
        with self._state_lock:
            if not self._is_open and self._thread is None:
                return
            self._is_open = False
            self._stop_event.set()
            self._wake_event.set()
            thread_to_join = self._thread
            self._thread = None

        # 立即唤醒可能阻塞在 read() 中的读线程
        with self._rx_cond:
            self._rx_cond.notify_all()

        if thread_to_join is not None and thread_to_join is not threading.current_thread():
            thread_to_join.join(timeout=1.5)

    def read(self, size: int = 1) -> bytes:
        if size <= 0:
            return b""

        timeout = self._config.timeout
        deadline: Optional[float] = None
        if timeout is not None and timeout >= 0:
            deadline = time.perf_counter() + timeout

        with self._rx_cond:
            while len(self._rx_buf) == 0:
                if not self._is_open:
                    return b""
                if timeout == 0:
                    return b""
                if deadline is not None:
                    remaining = deadline - time.perf_counter()
                    if remaining <= 0:
                        return b""
                    self._rx_cond.wait(timeout=remaining)
                else:
                    self._rx_cond.wait(timeout=0.05)

            take = min(size, len(self._rx_buf))
            data = bytes(self._rx_buf[:take])
            del self._rx_buf[:take]
            return data

    def write(self, data: bytes) -> int:
        if not self.is_open:
            raise SerialOperationError(
                kind=SerialErrorKind.DEVICE_DISCONNECTED,
                port=self.port_name,
                message_zh=f"虚拟串口 {self.port_name} 未打开，无法发送数据。",
                suggestion_zh="请先点击“打开串口”连接虚拟单片机后再发送指令。",
            )

        raw = bytes(data)
        if not raw:
            return 0

        with self._cmd_lock:
            frames = self._cmd_parser.feed(raw)

        for frame in frames:
            self._handle_command_frame(frame)

        return len(raw)

    # ------------------------------------------------------------------
    # 运行时控制与故障注入接口（Section 5.6 冻结签名）
    # ------------------------------------------------------------------

    def set_output_mode(self, mode: str) -> None:
        normalized = mode.strip().lower()
        if normalized not in _VALID_OUTPUT_MODES:
            raise ValueError(
                f"不支持的输出模式 {mode!r}，可选值为 {_VALID_OUTPUT_MODES}"
            )
        with self._state_lock:
            self._output_mode = normalized
        self._wake_event.set()

    def get_output_mode(self) -> str:
        with self._state_lock:
            return self._output_mode

    def set_sample_rate(self, rate_hz: int) -> None:
        clamped = _clamp_rate_hz(rate_hz)
        with self._state_lock:
            self._sample_rate_hz = clamped
        self._wake_event.set()

    def get_sample_rate(self) -> int:
        with self._state_lock:
            return self._sample_rate_hz

    def get_led_state(self) -> LedState:
        with self._state_lock:
            return LedState(led_on=self._led_on, mode=self._led_mode)

    def inject_crc_errors(self, count: int = 1) -> None:
        n = max(0, int(count))
        if n <= 0:
            return
        with self._state_lock:
            if self._is_open:
                self._emit_corrupted_crc_frames_locked(n)
            else:
                self._pending_crc_errors += n
        self._wake_event.set()

    def inject_frame_drops(self, count: int = 1) -> None:
        n = max(0, int(count))
        if n <= 0:
            return
        with self._state_lock:
            self._pending_frame_drops += n
        self._wake_event.set()

    def inject_garble_burst(self, num_bytes: int = 128) -> None:
        n = max(1, int(num_bytes))
        with self._state_lock:
            garble = _make_garble_bytes(n, self._rng)
        self._push_rx_bytes(garble)

    def set_baud_mismatch_simulation(self, enabled: bool) -> None:
        with self._state_lock:
            self._baud_mismatch_sim = bool(enabled)
        self._wake_event.set()

    def is_baud_mismatch_simulation(self) -> bool:
        with self._state_lock:
            return self._baud_mismatch_sim

    def get_internal_stats(self) -> Dict[str, int]:
        with self._state_lock:
            return {
                "tx_sensor_frames": self._tx_sensor_frames,
                "rx_commands": self._rx_commands,
                "injected_crc_errors": self._injected_crc_errors,
                "injected_drops": self._injected_drops,
            }

    # ------------------------------------------------------------------
    # 内部实现：字节推送、波形合成、命令闭环处理与后台线程
    # ------------------------------------------------------------------

    def _push_rx_bytes(self, chunk: bytes) -> None:
        if not chunk:
            return
        with self._rx_cond:
            if not self._is_open:
                return
            self._rx_buf.extend(chunk)
            overflow = len(self._rx_buf) - _MAX_RX_BUFFER_BYTES
            if overflow > 0:
                del self._rx_buf[:overflow]
            self._rx_cond.notify_all()

    def _sample_channels_locked(self, elapsed_s: float, dt_s: float) -> tuple[float, float, float, float]:
        """生成 4 通道物理感实时波形（在持有 _state_lock 时调用）。"""
        # LED 点亮时的平滑热漂移（时间常数约 3s）
        target_heat = 1.6 if self._led_on else 0.0
        alpha = min(1.0, max(0.0, dt_s / 3.0))
        self._led_heat_c += (target_heat - self._led_heat_c) * alpha

        # CH1: 温度 ~25.0 ± 3.5 ℃（缓慢热漂移 + 轻微纹波 + LED 发热微响应）
        temp_c = (
            25.0
            + 2.4 * math.sin(2.0 * math.pi * 0.08 * elapsed_s)
            + 0.35 * math.sin(2.0 * math.pi * 0.42 * elapsed_s)
            + self._led_heat_c
            + self._rng.uniform(-0.06, 0.06)
        )

        # CH2: 电源电压 3.30 V ± 0.15 V 平滑正弦纹波
        voltage_v = (
            3.30
            + 0.135 * math.sin(2.0 * math.pi * 0.50 * elapsed_s)
            + 0.012 * math.cos(2.0 * math.pi * 2.00 * elapsed_s)
            + self._rng.uniform(-0.004, 0.004)
        )

        # CH3: 电机转速 1200 ± 250 RPM 平滑调速曲线
        rpm = (
            1200.0
            + 215.0 * math.sin(2.0 * math.pi * 0.18 * elapsed_s)
            + 32.0 * math.sin(2.0 * math.pi * 0.80 * elapsed_s)
            + self._rng.uniform(-2.5, 2.5)
        )

        # CH4: 参考波形 (-2.0 .. +2.0)，前 6s 为清晰 PWM 方波、后 6s 为平滑三角波循环交替
        cycle_pos = elapsed_s % 12.0
        if cycle_pos < 6.0:
            # 0.5 Hz PWM 方波（LED 点亮时占空比 60%，熄灭时 40%）
            duty = 0.60 if self._led_on else 0.40
            phase = (elapsed_s * 0.5) % 1.0
            custom_ch4 = 2.0 if phase < duty else -2.0
        else:
            # 0.5 Hz 三角波 (-2.0 .. +2.0)
            phase = (elapsed_s * 0.5) % 1.0
            custom_ch4 = -2.0 + 8.0 * phase if phase < 0.5 else 6.0 - 8.0 * phase

        return (temp_c, voltage_v, rpm, custom_ch4)

    def _emit_corrupted_crc_frames_locked(self, count: int) -> None:
        """
        发出指定数量的单字节 CRC 篡改传感器帧（保持 AA 55 帧头与 0D 0A 帧尾完好）。
        不推进 _seq，从而使 CRC 错帧注入与丢帧注入两个故障演示维度完全正交、精确可测。
        """
        now = time.perf_counter()
        elapsed_s = max(0.0, now - self._start_mono)
        batch = bytearray()
        for _ in range(count):
            ch1, ch2, ch3, ch4 = self._sample_channels_locked(elapsed_s, 0.0)
            good_frame = bytearray(
                build_sensor_4ch_frame(self._seq, ch1, ch2, ch3, ch4)
            )
            # 帧结构: ... payload | crc8 (-3) | 0x0D (-2) | 0x0A (-1)
            good_frame[-3] ^= 0x5A
            batch.extend(good_frame)
            self._injected_crc_errors += 1
        self._push_rx_bytes(bytes(batch))

    def _handle_command_frame(self, frame) -> None:
        """闭环处理 PC 下发的二进制控制指令并立即生成应答帧。"""
        ftype = frame.frame_type
        payload: bytes = frame.payload
        response_chunks: list[bytes] = []

        with self._state_lock:
            self._rx_commands += 1

            if ftype == FrameType.CMD_LED_CTRL and len(payload) == 2:
                raw_action, blink_period_x10ms = struct.unpack("<BB", payload)
                try:
                    action = LedAction(raw_action)
                except ValueError:
                    return

                now = time.perf_counter()
                if action == LedAction.OFF:
                    self._led_on = False
                    self._led_mode = LedMode.OFF
                elif action == LedAction.ON:
                    self._led_on = True
                    self._led_mode = LedMode.ON
                elif action == LedAction.TOGGLE:
                    self._led_on = not self._led_on
                    self._led_mode = LedMode.ON if self._led_on else LedMode.OFF
                elif action == LedAction.BLINK:
                    self._led_on = True
                    self._led_mode = LedMode.BLINK
                    period_s = max(1, int(blink_period_x10ms)) * 0.01
                    self._blink_half_period_s = max(0.01, period_s / 2.0)
                    self._next_blink_at = now + self._blink_half_period_s

                rsp = build_led_state_frame(self._led_on, self._led_mode)
                response_chunks.append(rsp)

                if self._output_mode != "csv":
                    mode_zh = {
                        LedMode.OFF: "关闭(OFF)",
                        LedMode.ON: "常亮(ON)",
                        LedMode.BLINK: f"闪烁(BLINK {int(self._blink_half_period_s * 2000)}ms)",
                    }[self._led_mode]
                    log_msg = (
                        f"[虚拟MCU] LED控制回执: "
                        f"状态={'亮' if self._led_on else '灭'}, 模式={mode_zh}"
                    )
                    response_chunks.append(build_text_log_frame(log_msg))
                self._wake_event.set()

            elif ftype == FrameType.CMD_PING and len(payload) == 4:
                ping_id = (
                    frame.ping_id
                    if frame.ping_id is not None
                    else struct.unpack("<I", payload)[0]
                )
                response_chunks.append(build_pong_frame(ping_id))

            elif ftype == FrameType.CMD_SET_RATE and len(payload) == 2:
                raw_rate = (
                    frame.rate_hz
                    if frame.rate_hz is not None
                    else struct.unpack("<H", payload)[0]
                )
                clamped = _clamp_rate_hz(raw_rate)
                self._sample_rate_hz = clamped
                response_chunks.append(
                    build_text_log_frame(f"[虚拟MCU] 采样率已切换为 {clamped} Hz")
                )
                self._wake_event.set()

            elif ftype == FrameType.DATA_TEXT_LOG:
                text = frame.text_log or payload.decode("utf-8", errors="replace")
                if self._output_mode != "csv":
                    response_chunks.append(
                        build_text_log_frame(f"[虚拟MCU回显] {text[:180]}")
                    )

            baud_sim = self._baud_mismatch_sim
            if baud_sim and response_chunks:
                total_len = sum(len(c) for c in response_chunks)
                response_chunks = [_make_garble_bytes(total_len, self._rng)]

        for chunk in response_chunks:
            self._push_rx_bytes(chunk)

    def _emit_one_sample_locked(self, now: float, dt_s: float) -> bytes:
        """在持有 _state_lock 时生成单次采样周期对应的字节流。"""
        elapsed_s = max(0.0, now - self._start_mono)
        ch1, ch2, ch3, ch4 = self._sample_channels_locked(elapsed_s, dt_s)

        if self._baud_mismatch_sim:
            # 模拟波特率不匹配：持续输出高乱码率/控制字符/伪帧头字节流
            return _make_garble_bytes(32, self._rng)

        mode = self._output_mode
        out = bytearray()

        def _build_binary_sensor() -> bytes:
            # 仅在已经发送过至少 1 帧正常传感器帧后再执行丢帧跳号，
            # 确保接收端已完成首帧 last_seq 锚定，丢帧统计精确无漏计。
            if self._pending_frame_drops > 0 and self._tx_sensor_frames > 0:
                skip = min(self._pending_frame_drops, 1000)
                self._seq = (self._seq + skip) & 0xFFFF
                self._pending_frame_drops -= skip
                self._injected_drops += skip

            frame_bytes = build_sensor_4ch_frame(self._seq, ch1, ch2, ch3, ch4)
            self._seq = (self._seq + 1) & 0xFFFF
            self._tx_sensor_frames += 1
            return frame_bytes

        if mode == "binary":
            out.extend(_build_binary_sensor())
        elif mode == "csv":
            line = f"{ch1:.2f},{ch2:.3f},{ch3:.1f},{ch4:.2f}\r\n"
            out.extend(line.encode("ascii"))
            self._tx_sensor_frames += 1
        else:  # "mixed"
            tick = self._mixed_tick
            self._mixed_tick += 1
            if tick % 2 == 0:
                out.extend(_build_binary_sensor())
            else:
                prefix = "CH:" if (tick % 4 == 1) else ""
                line = f"{prefix}{ch1:.2f},{ch2:.3f},{ch3:.1f},{ch4:.2f}\r\n"
                out.extend(line.encode("ascii"))
                self._tx_sensor_frames += 1

            # 每 20 拍穿插一条 UTF-8 中文日志帧，展示 AUTO 混流与中文解码能力
            if tick > 0 and tick % 20 == 0:
                led_zh = "亮" if self._led_on else "灭"
                log_msg = (
                    f"[虚拟MCU混流] 帧序={self._seq} 温度={ch1:.1f}℃ "
                    f"电压={ch2:.2f}V 转速={ch3:.0f}RPM LED={led_zh}"
                )
                out.extend(build_text_log_frame(log_msg))

        return bytes(out)

    def _generator_loop(self) -> None:
        """
        后台仿真主循环：
        - 采用时间累加追赶批处理 (catch-up batching)，克服 Windows 15.6ms 定时器粒度，
          在 500~1000 Hz 高频压测下依然能输出精确的真实帧率；
        - 同步维护 LED BLINK 定时翻转并主动推送 `RSP_LED_STATE (0x81)`。
        """
        next_sample_at = time.perf_counter()
        last_sample_at = next_sample_at

        while not self._stop_event.is_set():
            now = time.perf_counter()
            out_batch = bytearray()

            with self._state_lock:
                if not self._is_open:
                    break

                rate_hz = self._sample_rate_hz
                period_s = 1.0 / float(rate_hz)

                # 若因系统休眠或速率切换落后过多，重锚时间避免突发洪峰
                if now - next_sample_at > 0.25:
                    next_sample_at = now

                # 1) 处理 LED BLINK 定时翻转
                if self._led_mode == LedMode.BLINK and now >= self._next_blink_at:
                    self._led_on = not self._led_on
                    self._next_blink_at = now + self._blink_half_period_s
                    blink_rsp = build_led_state_frame(self._led_on, LedMode.BLINK)
                    if self._baud_mismatch_sim:
                        out_batch.extend(_make_garble_bytes(len(blink_rsp), self._rng))
                    else:
                        out_batch.extend(blink_rsp)

                # 2) 追赶式生成传感器采样帧（单轮最多 64 帧，避免长时间占锁）
                emitted = 0
                while now >= next_sample_at and emitted < 64:
                    dt_s = max(0.0, now - last_sample_at)
                    last_sample_at = now
                    out_batch.extend(self._emit_one_sample_locked(now, dt_s))
                    next_sample_at += period_s
                    emitted += 1

                # 计算下次唤醒等待时间
                wait_s = next_sample_at - time.perf_counter()
                if self._led_mode == LedMode.BLINK:
                    blink_wait = self._next_blink_at - time.perf_counter()
                    wait_s = min(wait_s, blink_wait)

            if out_batch:
                self._push_rx_bytes(bytes(out_batch))

            # 等待到下一拍（或被 set_sample_rate / LED / close 立即唤醒）
            if wait_s > 0.0005:
                self._wake_event.wait(timeout=min(wait_s, 0.02))
                self._wake_event.clear()
            else:
                # 高频满负荷追赶时轻微让出时间片，避免饥饿读线程
                time.sleep(0.0005)
