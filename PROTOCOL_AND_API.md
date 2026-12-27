# L1-PC-024《串口调试助手上位机》架构冻结与接口契约 (`PROTOCOL_AND_API.md`)

> **文档状态**: FROZEN (v1.0) — 由 `architect` 基于真机环境实测冻结。  
> **适用范围**: `core-dev`、`ui-dev`、`sim-test`、`docs-writer` 四名并行协作成员必须严格遵循本文档的目录归属、二进制/CSV 协议字节序、CRC-8 算法、数据模型及 Python 模块签名，禁止擅自修改跨模块接口。

---

## 1. 环境实测结果与技术栈决策

### 1.1 本机环境实测记录（2026-11-21 实测）

所有探测命令均使用指定解释器 `C:\Users\ThinkBook\AppData\Local\Programs\Python\Python315\python.exe` 执行（注意：严禁直接调用裸命令 `python`，避免命中 WindowsApps 存根）：

| 探测项 | 实测结果 | 说明 |
|---|---|---|
| Python 版本 | `3.15.1 (MSC v.1951 64 bit AMD64)` | 最新 Python 3.15，第三方 C++ 扩展轮子稀缺 |
| `tkinter` / `ttk` | **可用**，Tcl/Tk `9.0.4` | `tk.Tk()` 创建/隐藏/销毁、`tk.Canvas` 绘图正常 |
| 可用 ttk 主题 | `winnative`, `clam`, `alt`, `default`, `classic`, `vista`, `xpnative` | 默认 `vista`；自定义深浅色主题推荐使用 `clam` |
| `Pillow` (`PIL`) | **已安装 `13.0.0`** | `Image`、`ImageDraw`、`ImageTk.PhotoImage` 实测通过 |
| `pyserial` | **已成功安装 `3.5`**（纯 Python wheel `90 kB`） | `serial.tools.list_ports.comports()` 实测正常（当前本机无物理 COM 口，内置虚拟单片机必不可少） |
| Windows 系统字体 | `msyh.ttc`, `simhei.ttf`, `consola.ttf`, `segoeui.ttf`, `arial.ttf` 均存在 | Pillow 离屏导出 PNG 波形截图支持中文无乱码 |

### 1.2 技术栈选型与对比

**最终冻结技术栈**: **Python 3.15 + 原生 `tkinter`/`ttk` (`clam` 主题) + 高帧率自绘 `tk.Canvas` 示波器 + `Pillow 13.0` 离屏 PNG 渲染 + `pyserial 3.5`**。

| 候选方案 | 编译/安装成本 (Python 3.15) | 启动速度与稳定性 | 实时绘图性能 | 新手答辩可解释性 | 结论 |
|---|---|---|---|---|---|
| **Tkinter + 自绘 Canvas + Pillow (采用)** | **零编译**（仅 `pyserial` + `Pillow`） | 零编译即装即用，窗口冷/暖初始化约 0.5~1.2s，纯原生桌面窗口，无端口/防火墙冲突 | 预分配 4 条 polyline + `coords()` 原地更新，300点默认窗 1247.8 FPS / 1000点满窗 738.4 FPS（UI 限频 ~30 FPS） | **极佳**：无黑盒框架，大一萌新可逐行讲清事件循环与坐标映射 | **最优冻结方案** |
| PySide6 / PyQt6 + pyqtgraph | 高：CPython 3.15 缺少预编译 `cp315` wheel，需编译 Qt C++ | 体积 > 200MB | 极高 | 中等（信号槽/C++绑定较重） | 放弃 |
| Tkinter + matplotlib | 高：依赖 `numpy` + C/C++ 扩展编译 | 启动较慢，动态重绘易卡顿 | 较差（需复杂 blitting 优化） | 中等 | 放弃 |
| Web (FastAPI + ECharts) | 中 | 需起本地 HTTP/WS 服务，易受端口占用与浏览器弹窗干扰 | 高 | 需跨前后端两套语言 | 放弃 |

---

## 2. 目录结构与文件归属矩阵（并行零冲突边界）

```text
L1-PC-024_串口调试助手上位机/
├── PROTOCOL_AND_API.md              [architect] 冻结架构、协议与API契约（本文档）
├── requirements.txt                 [architect] 最小依赖清单
├── README.md                        [docs-writer] 项目总览入口
├── app.py                           [ui-dev] 主程序入口（高DPI感知 + 注册虚拟单片机 + 启动MainWindow）
├── 启动上位机.bat                     [ui-dev] Windows 一键启动脚本（优先定位Python315）
├── core/                            [core-dev] 核心业务与通信引擎（严禁依赖 ui/ 或 sim_and_tests/）
│   ├── __init__.py
│   ├── models.py                    数据模型、枚举、常量与配置
│   ├── codec.py                     UTF-8/GBK 增量解码、HEX 严格正则校验与格式化、波特率失配检测
│   ├── protocol.py                  CRC-8/SMBUS、二进制帧编解码、CSV解析、帧同步与丢帧率统计
│   ├── serial_manager.py            BaseTransport抽象、RealSerialTransport、SerialManager多线程引擎
│   └── recorder.py                  RX日志(.txt/.csv)导出、波形数据保存(.csv)与波形回放控制器
├── ui/                              [ui-dev] 图形界面层（仅通过事件队列与方法调用 core/）
│   ├── __init__.py
│   ├── theme.py                     clam 主题样式表、配色常量、字体工具、高DPI适配
│   ├── waveform_canvas.py           4通道高帧率 Canvas 示波器 + 归一化/手动缩放 + Pillow PNG导出 + 回放控制条
│   ├── control_panel.py             左侧串口配置栏、状态指示灯、TX/RX字节统计、协议健康统计
│   ├── device_panel.py              MCU 闭环控制（LED 4模式/采样率/PING）+ 4通道实时数字仪表 + 虚拟MCU故障注入
│   ├── terminal_panel.py            RX 接收区（UTF-8/GBK/HEX无损切换、毫秒时间戳、暂停、导出）+ TX 发送区（定时/预设/HEX校验）
│   └── main_window.py               主窗体拼装、after() 批处理轮询、波特率异常告警横幅、快捷键与关闭清理
├── sim_and_tests/                   [sim-test] 零硬件仿真、自动化压测与下位机参考代码
│   ├── __init__.py
│   ├── virtual_mcu.py               VirtualMCUTransport(BaseTransport) 虚拟单片机闭环仿真器
│   ├── auto_test.py                 自动化功能验证 + 高频压力测试 + 5大避坑验证脚本
│   └── firmware_ref/
│       ├── ch32_uart_demo.c         CH32V307/CH32V203 完整 C 语言串口闭环通信示例固件
│       └── fpga_riscv_uart_spec.md  Artix-7 RISC-V 软核 UART 硬件寄存器与通信协议对接文档
└── docs/                            [docs-writer] 完整工程与答辩文档
    ├── README_使用说明.md
    ├── 设计报告与实验数据记录表.md
    └── 项目复盘与避坑记录.md
    
```

### 模块单向依赖图（DAG，严禁循环导入）

```text
core.models (pure stdlib)
   ├── core.codec
   ├── core.protocol
   └── core.recorder
          │
          ▼
core.serial_manager (pyserial + models + codec + protocol)
          │
          ├──────────────────────────────────────────┐
          ▼                                          ▼
sim_and_tests.virtual_mcu (实现 BaseTransport)      ui.* (tkinter + Pillow + core.*)
          │                                          │
          └──────────────► app.py ◄──────────────────┘
                 (在入口处将 VirtualMCUTransport 注册进 SerialManager)
```

---

## 3. 通信协议冻结规范

本系统同时支持 **高可靠二进制帧协议** 与 **兼容文本 CSV 协议**，并在默认 `AUTO` 模式下实现无感混流解析。

### 3.1 二进制帧结构 (`0xAA 0x55 ... 0x0D 0x0A`)

所有多字节数值均采用 **小端序 (Little-Endian, `<`)**。单帧总长度 = `N + 7` 字节（`0 <= N <= 240`，最大帧长 `247` 字节）。

| 偏移 | 字段名 | 长度 (Bytes) | 类型 / 取值 | 说明 |
|---|---|---|---|---|
| `0..1` | `HEADER` | 2 | `0xAA 0x55` | 固定帧头同步字 |
| `2` | `frame_type` | 1 | `uint8` | 帧类型 ID（见 3.2 节） |
| `3` | `length` | 1 | `uint8` (`0..240`) | `payload` 有效载荷字节数 `N` |
| `4..4+N-1` | `payload` | `N` | 小端序字节流 | 业务载荷 |
| `4+N` | `crc8` | 1 | `uint8` | 对 `[frame_type, length, *payload]` 计算的 CRC-8/SMBUS |
| `5+N..6+N` | `TAIL` | 2 | `0x0D 0x0A` | 固定帧尾 (`\r\n`) |

### 3.2 帧类型与载荷定义 (`FrameType`)

| `frame_type` | 名称 | 方向 | `length` | Struct 格式 (小端) | 载荷字段说明 |
|---|---|---|---|---|---|
| `0x01` | `CMD_LED_CTRL` | PC → MCU | `2` | `<BB` | `action`: `0=OFF, 1=ON, 2=TOGGLE, 3=BLINK`；`blink_period_x10ms`: 闪烁周期单位 10ms（如 `50`=500ms，非 BLINK 时填 `0`） |
| `0x81` | `RSP_LED_STATE` | MCU → PC | `2` | `<BB` | `led_on`: `0=灭, 1=亮`；`mode`: `0=OFF, 1=ON, 3=BLINK`（闭环状态回执） |
| `0x02` | `DATA_SENSOR_4CH` | MCU → PC | `18` | `<Hffff` | `seq` (`uint16`, `0..65535` 循环递增，用于精确丢帧率统计) + 4×`float32`: `temp_c` (温度℃), `voltage_v` (电压V), `rpm` (转速RPM), `custom_ch4` (自定义通道) |
| `0x04` | `CMD_PING` | PC → MCU | `4` | `<I` | `ping_id` (`uint32`)，用于链路连通性与往返延迟 (RTT) 测量 |
| `0x84` | `RSP_PONG` | MCU → PC | `4` | `<I` | `ping_id` (`uint32`)，原样回显 `CMD_PING` 中的 `ping_id` |
| `0x05` | `CMD_SET_RATE` | PC → MCU | `2` | `<H` | `rate_hz` (`uint16`，采样上报频率 `1..1000` Hz) |
| `0x10` | `DATA_TEXT_LOG` | 双向 | `0..240` | UTF-8 bytes | 封装在可靠帧内的调试日志文本 |

### 3.3 CRC-8/SMBUS 算法与双语言参考实现

- **标准名称**: `CRC-8 / SMBUS`
- **参数**: `Width = 8`, `Poly = 0x07`, `Init = 0x00`, `RefIn = False`, `RefOut = False`, `XorOut = 0x00`
- **标准自检值**: `crc8(b"123456789") == 0xF4`（已由 Python 3.15.1 实测验证）
- **校验范围**: `[frame_type, length] + payload`（不含帧头 `0xAA 0x55` 与帧尾 `0x0D 0x0A`）

**Python 参考实现 (`core/protocol.py`)**:
```python
def crc8_smbus(data: bytes | bytearray | memoryview) -> int:
    crc = 0x00
    for b in data:
        crc ^= b
        for _ in range(8):
            if crc & 0x80:
                crc = ((crc << 1) ^ 0x07) & 0xFF
            else:
                crc = (crc << 1) & 0xFF
    return crc
```

**C 语言参考实现 (`sim_and_tests/firmware_ref/ch32_uart_demo.c`)**:
```c
uint8_t crc8_smbus(const uint8_t *data, uint16_t len) {
    uint8_t crc = 0x00;
    for (uint16_t i = 0; i < len; i++) {
        crc ^= data[i];
        for (uint8_t bit = 0; bit < 8; bit++) {
            if (crc & 0x80) {
                crc = (uint8_t)((crc << 1) ^ 0x07);
            } else {
                crc = (uint8_t)(crc << 1);
            }
        }
    }
    return crc;
}
```

### 3.4 机器实测黄金测试向量（Python 3.15.1 已校验）

以下测试向量必须被 `core-dev` 与 `sim-test` 作为自动化单元测试的断言基准：

1. **向量 1 (`CMD_LED_CTRL`, BLINK 500ms)**
   - 输入: `frame_type=0x01`, `action=3 (BLINK)`, `blink_period_x10ms=50 (0x32)`
   - CRC8 输入: `01 02 03 32` → `CRC8 = 0x61`
   - 完整帧 (9B): `AA 55 01 02 03 32 61 0D 0A`

2. **向量 2 (`DATA_SENSOR_4CH`, seq=1, temp=25.5℃, voltage=3.3V, rpm=1200.0, custom=-1.25)**
   - 输入: `frame_type=0x02`, `struct.pack('<Hffff', 1, 25.5, 3.3, 1200.0, -1.25)`
   - 载荷 (18B): `01 00 00 00 CC 41 33 33 53 40 00 00 96 44 00 00 A0 BF`
   - CRC8 输入: `02 12` + 上述 18B → `CRC8 = 0x78`
   - 完整帧 (25B): `AA 55 02 12 01 00 00 00 CC 41 33 33 53 40 00 00 96 44 00 00 A0 BF 78 0D 0A`

3. **向量 3 (`CMD_PING`, ping_id=0x12345678)**
   - 输入: `frame_type=0x04`, `struct.pack('<I', 0x12345678)` → `78 56 34 12`
   - CRC8 输入: `04 04 78 56 34 12` → `CRC8 = 0x23`
   - 完整帧 (11B): `AA 55 04 04 78 56 34 12 23 0D 0A`

**补充参考向量**:
- **向量 4 (`RSP_LED_STATE`, led_on=1, mode=3)**: `AA 55 81 02 01 03 ED 0D 0A` (`CRC8=0xED`, 9B)
- **向量 5 (`CMD_SET_RATE`, rate_hz=100)**: `AA 55 05 02 64 00 39 0D 0A` (`CRC8=0x39`, 9B)
- **向量 6 (`DATA_TEXT_LOG`, `"OK"`)**: `AA 55 10 02 4F 4B DF 0D 0A` (`CRC8=0xDF`, 9B)

### 3.5 兼容文本 CSV 协议格式

为了兼容最简单的 `printf` 单片机调试程序，解析器同时支持以下以 `\n`（或 `\r\n`）结尾的文本行：
- **裸 CSV 格式**: `ch1,ch2,ch3,ch4\n`（允许 2~4 个合法有限浮点数，逗号前后允许空格，例如 `25.50, 3.30, 1200.0, -1.25\r\n`）。不匹配单个孤立数字，避免误把普通日志编号当作波形。
- **带前缀格式**: `CH:ch1,ch2,ch3,ch4\n` 或 `DATA:ch1,ch2,ch3,ch4\n`（前缀不区分大小写，允许 1~4 个合法有限浮点数）。
- 若提供通道数少于 4，右侧缺省通道补 `0.0`，生成 `SensorSample(timestamp_s=..., seq=None, channels=(c1, c2, c3, c4), source="csv")` 并封装为 `ParsedFrame(frame_type=FrameType.CSV_SENSOR_4CH, ...)`。

### 3.6 `ProtocolParser` 状态机与丢帧率计算冻结规则

1. **缓冲保护（先解析后裁剪）**: 内部 `bytearray` 缓冲上限 `65536` 字节；每次 `feed()` **先执行一轮协议解析**消费所有完整帧，仅当未解析残余字节仍超过 `65536` 字节时才丢弃最旧未解析字节并计入 `sync_errors`（支持单次 `>64 KB` 大块粘包零损拆解，且杜绝内存泄漏）。
2. **粘包与断包处理**: 每次 `feed(chunk: bytes) -> list[ParsedFrame]` 循环解析直到缓冲内无完整帧，未收齐的尾部分片留待下一次 `feed()` 续拼。
3. **二进制帧错误判定**:
   - 找到 `0xAA 0x55` 但 `frame_type` 不在合法线上帧类型集合或 `length > 240` → `sync_errors += 1`，丢弃 1 字节继续重同步。
   - 收齐 `length + 7` 字节但帧尾不是 `0x0D 0x0A` → `tail_errors += 1`, `sync_errors += 1`，丢弃 1 字节继续重同步（避免漏掉载荷后紧跟的真帧头）。
   - 帧尾为 `0x0D 0x0A` 但 `CRC8` 不匹配 → `crc_errors += 1`，消费掉该损坏帧的 `length + 7` 字节（确保单帧 1-bit 翻转精确计数为 **1 次 CRC 错帧**）。
4. **`AUTO` 混流模式与伪帧头恢复**:
   - 队首为 `0xAA 0x55`（或仅剩单字节 `0xAA` 待续）时走二进制帧解析（对定长帧类型提前校验载荷长度，长度不匹配立即判错不等待 `NEED_MORE`）；若队首 `0xAA 0x55` 携带合法类型与长度但尚处于 `NEED_MORE` 且其后已出现新 `0xAA 0x55` 帧头或完整文本 CSV 行（其中 `DATA_TEXT_LOG (0x10)` 显式跳过 CSV 行探测，防止日志载荷内含 CSV 文本断包被误吞），则自动识别为伪帧头并回退 1 字节救回后续 CSV / 二进制帧；
   - 否则寻找队首之后最早出现的 `\n` 或 `0xAA 0x55`：若先见 `\n` 则按文本行尝试 CSV 解析（非 CSV 则视为普通串口日志，不误报 `sync_errors`）；若先见 `0xAA 0x55` 则跳过前缀字节并定位到帧头（若跳过的字节含非文本控制字节则计入 `sync_errors`）。
5. **精确丢帧率公式 (`DATA_SENSOR_4CH`)**:
   - 维护 `last_seq: Optional[int]`、`received_sensor_frames: int`、`expected_sensor_frames: int`、`dropped_frames: int`。
   - 首帧：`last_seq = seq`，`received_sensor_frames += 1`，`expected_sensor_frames += 1`。
   - 后续帧：`delta = (seq - last_seq) & 0xFFFF`。
     - `delta == 0`：重复帧，仅 `received_sensor_frames += 1`。
     - `1 <= delta <= 32768`：正常前向步进，`dropped_frames += (delta - 1)`，`expected_sensor_frames += delta`，`received_sensor_frames += 1`，`last_seq = seq`。
     - `delta > 32768`：判定下位机复位或重启，重锚 `last_seq = seq`，`received_sensor_frames += 1`，`expected_sensor_frames += 1`。
   - `drop_rate_percent = 0.0 if expected_sensor_frames == 0 else (dropped_frames / expected_sensor_frames) * 100.0`。

---

## 4. 5 大官方避坑防护架构设计

| 官方避坑点 | 负责模块 | 冻结实现机制 |
|---|---|---|
| **坑 1: 串口被占用/权限不足/热拔插崩溃** | `core/serial_manager.py` + `ui/main_window.py` | 捕获 `SerialTimeoutException`/`SerialException`/`PermissionError`/`OSError`，映射为结构化 `SerialOperationError(kind, port, message_zh, suggestion_zh)`；其中 `WRITE_TIMEOUT` 仅报错不误关串口，读线程热拔插断线自动收尾并清空 `current_config`、发射 `ERROR`+`DISCONNECTED` 事件，UI 弹窗/状态栏友好提示并支持一键刷新重连，绝不闪退。 |
| **坑 2: 波特率不匹配导致满屏乱码** | `core/codec.py` (`BaudMismatchDetector`) + `core/serial_manager.py` + `ui/main_window.py` | 滑动窗口监测（`window_bytes=256`, `min_bytes=32`, 冷却 `3.0s`）：文本流 `\ufffd` 占比 ≥ 25% 或非打印控制字节占比 ≥ 35%（且无有效帧），或二进制流连续 `sync_errors >= 16` 且 0 有效帧时，发射 `EventKind.BAUD_WARNING`，UI 顶部弹出可关闭琥珀色告警条并给出常用波特率排查建议（9600/115200/921600）。 |
| **坑 3: 高速流缓冲区溢出与 UI 卡死** | `core/serial_manager.py` + `ui/main_window.py` + `ui/waveform_canvas.py` + `ui/terminal_panel.py` | 独立守护读线程 (`serial-rx-worker`) 批量抽干 OS 串口缓冲；使用 **`collections.deque` + `threading.Lock` 有界事件队列（上限 4096）**（常规背压下原地淘汰最旧低优先级事件并计数 `queue_dropped_events`，严格保证 `CONNECTED`/`DISCONNECTED`/`ERROR`/`BAUD_WARNING` 高优事件队首 FIFO 保序；极端全高优饱和边界下，新到高优事件挤出队首最旧高优事件、新到低优事件直接丢弃，永不阻塞 IO 线程）；UI 主线程通过 `after(20, ...)` 批量拉取事件、Canvas 限频 ~30 FPS 增量 `coords()` 重绘、终端采用双层有界架构（UI 视口环形窗口 `5,200` 行上限 / `5,000` 条显示时间轴 + 后台 `100,000` 条 / `32 MB` `raw_bytes` 无损会话导出缓存，O(Window) 尾部重绘仅 `~18.8~29.6 ms`）。 |
| **坑 4: UTF-8/GBK 中文乱码与跨包拆字** | `core/codec.py` + `ui/terminal_panel.py` | 使用 `codecs.getincrementaldecoder(enc)("replace")` 做跨分包状态解码（彻底消除汉字被 USB 串口分片切碎成 ``）；同时保留每条日志原始 `raw_bytes`，切换 UTF-8/GBK 时基于 `raw_bytes` 全量无损重渲染。 |
| **坑 5: HEX 与文本模式混淆/非法 HEX 发送** | `core/codec.py` + `ui/terminal_panel.py` | **单一数据源原则**：`LogRecord.raw_bytes` 永久保存原始字节，HEX/Text 显示自由无损互转；发送端使用严格正则校验 `parse_hex_string()` / `validate_hex_string()`，拒绝奇数位或非法字符，实时给出中文错误定位提示，禁止发出错误字节。 |

---

## 5. 各模块冻结 Python 接口契约

### 5.1 `core/models.py` (由 `core-dev` 实现)

```python
from __future__ import annotations
from dataclasses import dataclass, field
from enum import Enum, IntEnum
from typing import Any, Optional, Tuple

FRAME_HEADER: bytes = b"\xAA\x55"
FRAME_TAIL: bytes = b"\x0D\x0A"
MAX_PAYLOAD_LEN: int = 240
VIRTUAL_MCU_PORT: str = "VIRTUAL-MCU"

DEFAULT_CHANNEL_NAMES: Tuple[str, str, str, str] = ("温度(℃)", "电压(V)", "转速(RPM)", "自定义CH4")
DEFAULT_CHANNEL_UNITS: Tuple[str, str, str, str] = ("℃", "V", "RPM", "")
DEFAULT_CHANNEL_COLORS: Tuple[str, str, str, str] = ("#D97757", "#6A9BCC", "#788C5D", "#C46686")
STANDARD_BAUDRATES: Tuple[int, ...] = (9600, 19200, 38400, 57600, 115200, 230400, 460800, 921600)


class TextEncoding(str, Enum):
    UTF8 = "utf-8"
    GBK = "gbk"


class ProtocolMode(str, Enum):
    AUTO = "auto"
    BINARY = "binary"
    TEXT_CSV = "csv"


class FrameType(IntEnum):
    CMD_LED_CTRL = 0x01
    DATA_SENSOR_4CH = 0x02
    CMD_PING = 0x04
    CMD_SET_RATE = 0x05
    DATA_TEXT_LOG = 0x10
    RSP_LED_STATE = 0x81
    RSP_PONG = 0x84
    CSV_SENSOR_4CH = 0xF0  # 内部虚拟类型：表示由文本CSV解析得到的4通道样本


class LedAction(IntEnum):
    OFF = 0
    ON = 1
    TOGGLE = 2
    BLINK = 3


class LedMode(IntEnum):
    OFF = 0
    ON = 1
    BLINK = 3


class SerialErrorKind(str, Enum):
    PORT_IN_USE = "port_in_use"
    PORT_NOT_FOUND = "port_not_found"
    DEVICE_DISCONNECTED = "device_disconnected"
    WRITE_TIMEOUT = "write_timeout"
    INVALID_CONFIG = "invalid_config"
    UNKNOWN = "unknown"


class EventKind(str, Enum):
    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    RX_RAW = "rx_raw"            # payload: LogRecord
    TX_RAW = "tx_raw"            # payload: LogRecord
    FRAME = "frame"              # payload: ParsedFrame
    BAUD_WARNING = "baud_warning" # payload: BaudWarning
    ERROR = "error"              # payload: SerialOperationError


@dataclass(frozen=True)
class PortInfo:
    device: str                  # e.g. "COM3" or "VIRTUAL-MCU"
    description: str             # 友好描述
    hwid: str = ""
    is_virtual: bool = False

    @property
    def display_label(self) -> str:
        return f"{self.device} — {self.description}" if self.description else self.device


@dataclass
class SerialConfig:
    port: str
    baudrate: int = 115200
    bytesize: int = 8            # 5, 6, 7, 8
    parity: str = "N"            # "N", "E", "O", "M", "S"
    stopbits: float = 1.0        # 1.0, 1.5, 2.0
    timeout: float = 0.02        # 读超时(s)，短超时保证线程可快速退出
    protocol_mode: ProtocolMode = ProtocolMode.AUTO


@dataclass(frozen=True)
class LedState:
    led_on: bool
    mode: LedMode


@dataclass(frozen=True)
class SensorSample:
    timestamp_s: float                           # time.time() 秒级浮点时间戳
    channels: Tuple[float, float, float, float]  # (ch1, ch2, ch3, ch4)
    seq: Optional[int] = None                    # 二进制帧为 0..65535，CSV 为 None
    source: str = "binary"                       # "binary" | "csv" | "playback"
    elapsed_s: float = 0.0                       # 相对起始时间(s)，用于保存/回放


@dataclass(frozen=True)
class ParsedFrame:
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
    timestamp_s: float
    direction: str               # "RX" | "TX"
    raw_bytes: bytes             # 唯一真源（严禁覆盖）
    decoded_utf8_hint: str = ""  # 可选增量解码提示，切换编码时仍按 raw_bytes 重译


@dataclass
class ProtocolStats:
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
        if self.expected_sensor_frames <= 0:
            return 0.0
        return (self.dropped_frames / self.expected_sensor_frames) * 100.0

    def reset(self) -> None: ...
    def snapshot(self) -> "ProtocolStats": ...


@dataclass
class TrafficStats:
    tx_bytes: int = 0
    rx_bytes: int = 0
    tx_frames: int = 0
    queue_dropped_events: int = 0
    protocol: ProtocolStats = field(default_factory=ProtocolStats)


@dataclass(frozen=True)
class BaudWarning:
    timestamp_s: float
    reason_zh: str
    garble_ratio: float
    suggested_baudrates: Tuple[int, ...] = (9600, 115200, 921600)


class SerialOperationError(Exception):
    def __init__(
        self,
        kind: SerialErrorKind,
        port: str,
        message_zh: str,
        suggestion_zh: str = "",
        raw_error: Optional[Exception] = None,
    ) -> None: ...
    kind: SerialErrorKind
    port: str
    message_zh: str
    suggestion_zh: str
    raw_error: Optional[Exception]


@dataclass(frozen=True)
class SerialEvent:
    kind: EventKind
    timestamp_s: float
    payload: Any = None
```

### 5.2 `core/codec.py` (由 `core-dev` 实现)

```python
class HexValidationError(ValueError):
    def __init__(self, message_zh: str, invalid_token: str = "", position: int = -1) -> None: ...
    message_zh: str
    invalid_token: str
    position: int

def format_hex(data: bytes, uppercase: bool = True, sep: str = " ") -> str:
    """将原始 bytes 无损格式化为如 'AA 55 01 02' 的字符串。"""

def validate_hex_string(text: str) -> Tuple[bool, str]:
    """
    严格校验用户输入 HEX 字符串（允许空格/换行/制表符/逗号/短横线分隔，
    支持每字节可选 0x/0X 前缀，或无分隔偶数长度十六进制串）。
    返回 (True, "") 或 (False, 友好中文错误原因)。
    """

def parse_hex_string(text: str) -> bytes:
    """严格解析 HEX 字符串为 bytes；不合法时抛出 HexValidationError。"""

def decode_bytes(data: bytes, encoding: TextEncoding = TextEncoding.UTF8) -> str:
    """无状态安全解码（errors='replace'），用于 UTF-8/GBK 历史记录无损重渲染。"""

def encode_text(text: str, encoding: TextEncoding = TextEncoding.UTF8, append_crlf: bool = False) -> bytes:
    """将发送区文本按指定编码转为 bytes；若 GBK 遇到不可编码字符则抛出 ValueError（中文提示）。"""

def format_timestamp_ms(timestamp_s: float, with_date: bool = False) -> str:
    """格式化毫秒级时间戳，如 '14:23:05.128' 或 '2026-11-21 14:23:05.128'。"""


class IncrementalTextDecoder:
    """跨分包有状态中文解码器（防坑4：汉字多字节被拆包切碎不产生乱码）。"""
    def __init__(self, encoding: TextEncoding = TextEncoding.UTF8) -> None: ...
    @property
    def encoding(self) -> TextEncoding: ...
    def set_encoding(self, encoding: TextEncoding) -> None: ...
    def feed(self, chunk: bytes) -> str: ...
    def reset(self) -> None: ...


class BaudMismatchDetector:
    """波特率失配启发式检测器（防坑2）。"""
    def __init__(
        self,
        window_bytes: int = 256,
        min_bytes: int = 32,
        garble_threshold: float = 0.25,
        control_threshold: float = 0.35,
        sync_error_threshold: int = 16,
        cooldown_s: float = 3.0,
    ) -> None: ...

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

    def reset(self) -> None: ...
```

### 5.3 `core/protocol.py` (由 `core-dev` 实现)

```python
def crc8_smbus(data: bytes | bytearray | memoryview) -> int: ...

def build_frame(frame_type: FrameType | int, payload: bytes = b"") -> bytes:
    """封装 AA 55 + type + len + payload + crc8 + 0D 0A；len > 240 抛 ValueError。"""

def build_led_ctrl_frame(action: LedAction, blink_period_ms: int = 500) -> bytes:
    """构造 0x01 CMD_LED_CTRL 帧（blink_period_ms 自动按 10ms 步进限幅到 1..255，非 BLINK 时写 0）。"""

def build_led_state_frame(led_on: bool, mode: LedMode) -> bytes:
    """构造 0x81 RSP_LED_STATE 帧。"""

def build_sensor_4ch_frame(
    seq: int,
    temp_c: float,
    voltage_v: float,
    rpm: float,
    custom_ch4: float,
) -> bytes:
    """构造 0x02 DATA_SENSOR_4CH 帧（seq 自动 & 0xFFFF）。"""

def build_ping_frame(ping_id: int) -> bytes:
    """构造 0x04 CMD_PING 帧。"""

def build_pong_frame(ping_id: int) -> bytes:
    """构造 0x84 RSP_PONG 帧。"""

def build_set_rate_frame(rate_hz: int) -> bytes:
    """构造 0x05 CMD_SET_RATE 帧（限幅 1..1000 Hz）。"""

def build_text_log_frame(message: str) -> bytes:
    """构造 0x10 DATA_TEXT_LOG 帧（UTF-8 编码，超过 240B 自动截断或报错，约定按 UTF-8 字节安全截断 <= 240B）。"""

def parse_csv_line(line: str, timestamp_s: Optional[float] = None) -> Optional[SensorSample]:
    """解析 'ch1,ch2,ch3,ch4' 或 'CH:ch1,ch2,ch3,ch4' 文本行，成功返回 SensorSample(source='csv')，否则 None。"""


class ProtocolParser:
    def __init__(
        self,
        mode: ProtocolMode = ProtocolMode.AUTO,
        max_buffer_size: int = 65536,
    ) -> None: ...

    @property
    def mode(self) -> ProtocolMode: ...
    def set_mode(self, mode: ProtocolMode) -> None: ...
    @property
    def stats(self) -> ProtocolStats: ...
    def reset(self) -> None: ...

    def feed(self, chunk: bytes, timestamp_s: Optional[float] = None) -> list[ParsedFrame]:
        """喂入任意长度串口字节流（支持断包/粘包/混流），返回本次解析出的所有有效 ParsedFrame。"""
```

### 5.4 `core/serial_manager.py` (由 `core-dev` 实现)

```python
from abc import ABC, abstractmethod
from typing import Callable, List, Optional

class BaseTransport(ABC):
    """硬件串口与虚拟单片机的统一底层传输抽象（解耦 core 与 sim_and_tests）。"""
    @property
    @abstractmethod
    def port_name(self) -> str: ...
    @property
    @abstractmethod
    def is_open(self) -> bool: ...
    @property
    @abstractmethod
    def in_waiting(self) -> int: ...
    @abstractmethod
    def open(self) -> None: ...
    @abstractmethod
    def close(self) -> None: ...
    @abstractmethod
    def read(self, size: int = 1) -> bytes: ...
    @abstractmethod
    def write(self, data: bytes) -> int: ...


class RealSerialTransport(BaseTransport):
    """基于 pyserial.Serial 的物理串口封装，负责将底层异常翻译为 SerialOperationError。"""
    def __init__(self, config: SerialConfig) -> None: ...


class SerialManager:
    """线程安全的串口调度中心：守护读线程 + 协议解析 + 避坑检测 + 有界事件队列。"""
    def __init__(self, max_queue_size: int = 4096) -> None: ...

    def register_virtual_transport(
        self,
        port_name: str,
        description: str,
        factory: Callable[[SerialConfig], BaseTransport],
    ) -> None:
        """注册虚拟设备（如 'VIRTUAL-MCU'），使其自动出现在 list_ports() 顶部并支持 open()。"""

    def list_ports(self) -> List[PortInfo]:
        """扫描本机所有物理 COM 口（pyserial）并合并已注册虚拟端口。"""

    @property
    def is_connected(self) -> bool: ...
    @property
    def current_config(self) -> Optional[SerialConfig]: ...
    @property
    def active_transport(self) -> Optional[BaseTransport]: ...
    @property
    def protocol_mode(self) -> ProtocolMode: ...

    def set_protocol_mode(self, mode: ProtocolMode) -> None: ...
    def set_text_encoding(self, encoding: TextEncoding) -> None: ...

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
        失败时抛出 SerialOperationError（绝不抛出未处理原始系统异常）。
        """

    def close(self) -> None:
        """安全停止读线程并关闭底层传输，发射 DISCONNECTED 事件（幂等可重入）。"""

    def send_bytes(self, data: bytes) -> int:
        """线程安全发送原始字节，更新 tx_bytes 并发射 TX_RAW 事件；未连接时抛出 SerialOperationError。"""

    def send_text(self, text: str, encoding: TextEncoding = TextEncoding.UTF8, append_crlf: bool = False) -> int: ...
    def send_hex(self, hex_text: str) -> int: ...
    def send_led_ctrl(self, action: LedAction, blink_period_ms: int = 500) -> int: ...
    def send_ping(self, ping_id: Optional[int] = None) -> int:
        """发送 CMD_PING 并返回本次使用的 ping_id（方便调用方计算 RTT）。"""
    def send_set_rate(self, rate_hz: int) -> int: ...

    def poll_events(self, max_items: int = 200) -> List[SerialEvent]:
        """非阻塞批量取出事件队列（供 UI 的 root.after() 与自动化测试轮询）。"""

    def get_stats(self) -> TrafficStats:
        """返回线程安全的流量与协议统计快照。"""

    def reset_stats(self) -> None:
        """清零 TX/RX 计数与协议帧统计。"""
```

### 5.5 `core/recorder.py` (由 `core-dev` 实现)

```python
from pathlib import Path
from typing import Iterable, List, Optional, Sequence, Tuple

def export_logs_txt(
    path: str | Path,
    records: Sequence[LogRecord],
    *,
    hex_mode: bool = False,
    encoding: TextEncoding = TextEncoding.UTF8,
    include_timestamp: bool = True,
) -> int:
    """导出 RX/TX 日志到 .txt（UTF-8），返回导出条数。"""

def export_logs_csv(
    path: str | Path,
    records: Sequence[LogRecord],
    *,
    encoding: TextEncoding = TextEncoding.UTF8,
) -> int:
    """导出 RX/TX 日志到 .csv（UTF-8-SIG 兼容 Excel），列: timestamp_iso,timestamp_ms,direction,byte_len,hex,text。"""

def save_waveform_csv(
    path: str | Path,
    samples: Sequence[SensorSample],
    channel_names: Tuple[str, str, str, str] = DEFAULT_CHANNEL_NAMES,
) -> int:
    """保存波形采样记录到 .csv（UTF-8-SIG，含 # 元数据注释头 + elapsed_s 列），返回写入点数。"""

def load_waveform_csv(
    path: str | Path,
) -> Tuple[List[SensorSample], Tuple[str, str, str, str]]:
    """从波形 .csv 加载所有 SensorSample（source='playback'）及通道名称。"""


class WaveformPlayback:
    """波形回放状态机（支持 0.25x~4.0x 倍速、暂停、进度条双向拖拽）。"""
    def __init__(self) -> None: ...

    def load(self, path: str | Path) -> Tuple[int, float, Tuple[str, str, str, str]]:
        """加载文件并重置到 0；返回 (总样本数, 总时长秒, 通道名元组)。"""

    def load_samples(
        self,
        samples: Sequence[SensorSample],
        channel_names: Tuple[str, str, str, str] = DEFAULT_CHANNEL_NAMES,
    ) -> Tuple[int, float]: ...

    @property
    def is_loaded(self) -> bool: ...
    @property
    def is_playing(self) -> bool: ...
    @property
    def speed(self) -> float: ...
    @property
    def total_samples(self) -> int: ...
    @property
    def total_duration_s(self) -> float: ...
    @property
    def current_index(self) -> int: ...
    @property
    def current_time_s(self) -> float: ...
    @property
    def progress_ratio(self) -> float: ...   # 0.0 .. 1.0
    @property
    def channel_names(self) -> Tuple[str, str, str, str]: ...

    def play(self) -> None: ...
    def pause(self) -> None: ...
    def stop(self) -> None: ...
    def set_speed(self, speed: float) -> None:
        """设置倍速，限幅 0.25 .. 4.0。"""

    def seek_index(self, index: int) -> int: ...
    def seek_ratio(self, ratio: float) -> int: ...

    def advance(self, dt_s: float) -> List[SensorSample]:
        """按 dt_s * speed 推进回放时钟，返回新跨越的样本列表；到达末尾自动暂停。"""

    def get_window_at_current(self, max_points: int = 500) -> List[SensorSample]:
        """返回以 current_index 为右端点的最多 max_points 个历史样本（供拖拽进度条即时重绘）。"""
```

### 5.6 `sim_and_tests/virtual_mcu.py` (由 `sim-test` 实现)

```python
class VirtualMCUTransport(BaseTransport):
    """零硬件虚拟单片机仿真传输层（闭环响应 LED/PING/SET_RATE + 实时 4 通道波形 + 故障注入）。"""
    def __init__(
        self,
        config: SerialConfig,
        *,
        sample_rate_hz: int = 50,
        output_mode: str = "binary",   # "binary" | "csv" | "mixed"
        baud_mismatch_sim: bool = False,
    ) -> None: ...

    # BaseTransport 全部抽象方法: port_name, is_open, in_waiting, open, close, read, write

    # 运行时控制与答辩演示故障注入接口（供 UI device_panel 与 auto_test 调用）
    def set_output_mode(self, mode: str) -> None: ...
    def get_output_mode(self) -> str: ...
    def set_sample_rate(self, rate_hz: int) -> None: ...
    def get_sample_rate(self) -> int: ...
    def get_led_state(self) -> LedState: ...
    def inject_crc_errors(self, count: int = 1) -> None: ...
    def inject_frame_drops(self, count: int = 1) -> None: ...
    def inject_garble_burst(self, num_bytes: int = 128) -> None: ...
    def set_baud_mismatch_simulation(self, enabled: bool) -> None: ...
    def get_internal_stats(self) -> dict[str, int]:
        """返回 {'tx_sensor_frames': ..., 'rx_commands': ..., 'injected_crc_errors': ..., 'injected_drops': ...}"""
```

### 5.7 `ui/waveform_canvas.py` 关键公开接口（供 `main_window.py` 与 `auto_test.py` 调用）

```python
class WaveformCanvas(ttk.Frame):
    """4 通道高帧率示波器 + 工具栏 + Pillow PNG 离屏导出 + 回放控制条。"""
    def __init__(
        self,
        master: tk.Misc,
        channel_names: Tuple[str, str, str, str] = DEFAULT_CHANNEL_NAMES,
        channel_units: Tuple[str, str, str, str] = DEFAULT_CHANNEL_UNITS,
        channel_colors: Tuple[str, str, str, str] = DEFAULT_CHANNEL_COLORS,
        max_buffer_points: int = 10000,
        default_window_points: int = 300,
    ) -> None: ...

    def append_sample(self, sample: SensorSample) -> None: ...
    def append_samples(self, samples: Sequence[SensorSample]) -> None: ...
    def clear(self) -> None: ...
    def set_paused(self, paused: bool) -> None: ...
    def set_channel_visible(self, ch_index: int, visible: bool) -> None: ...
    def set_auto_y(self, enabled: bool) -> None: ...
    def set_normalized(self, enabled: bool) -> None: ...
    def set_y_range(self, y_min: float, y_max: float) -> None: ...
    def render_frame(self) -> None:
        """立即执行一帧 Canvas 增量重绘（供 MainWindow 限频调用及 auto_test 实测渲染 FPS）。"""
    def export_png(self, path: str | Path, width: int = 1280, height: int = 640) -> Path:
        """使用 Pillow 离屏高质量绘制当前波形、网格、坐标刻度与图例并保存为 PNG。"""
    def get_recorded_samples(self) -> List[SensorSample]: ...
    def load_playback_file(self, path: str | Path) -> None: ...
    def exit_playback_mode(self) -> None: ...
    def tick_playback(self, dt_s: float) -> None: ...
    @property
    def is_playback_mode(self) -> bool: ...
    @property
    def current_fps(self) -> float: ...
```

---

## 6. 交付与联调验收清单（各成员自检基线）

- **`core-dev`**:
  - `core/` 全部 6 文件无任何对 `ui` 或 `sim_and_tests` 的导入。
  - 所有 6 个协议黄金向量通过编码/解码往返断言，`crc8_smbus(b"123456789") == 0xF4`。
  - `ProtocolParser` 通过 1 字节拆包、100 帧粘包、单字节 CRC 篡改、序列号跳变丢帧率、AUTO 混流 CSV 测试。
  - `SerialManager`、`BaudMismatchDetector`、`IncrementalTextDecoder`、`WaveformPlayback` 全部按契约签名实现。
- **`ui-dev`**:
  - `app.py` 正常启动，默认端口列表首位可见 `VIRTUAL-MCU`，零硬件可直接一键连接看到 4 通道实时波形与 LED 闭环控制。
  - 完整覆盖 6 项必做 + 4 项进阶功能 + 5 大避坑防护可视化反馈。
  - `export_png()` 使用 Pillow 离屏绘制（不依赖 `ImageGrab` 截屏），支持中文图例且永不黑屏。
  - `启动上位机.bat` 正确探测 Python 3.15 解释器并启动 `app.py`。
- **`sim-test`**:
  - `VirtualMCUTransport` 完整响应 `CMD_LED_CTRL`/`CMD_PING`/`CMD_SET_RATE`，支持 Binary/CSV/Mixed 模式与故障注入。
  - `auto_test.py` 可用 `C:\Users\ThinkBook\AppData\Local\Programs\Python\Python315\python.exe -m sim_and_tests.auto_test` 一键运行，输出真实可复现的吞吐率、RTT 延迟、Canvas 渲染 FPS、丢帧率、CRC 错帧注入与 5 大避坑实测数据。
  - `ch32_uart_demo.c` 与 `fpga_riscv_uart_spec.md` 与本文档第 3 节字节序、CRC-8 多项式 `0x07`、帧类型 ID 100% 一致。
- **`docs-writer`**:
  - 文档中的协议字节示例、测试向量、模块结构、实测数据表格全部对齐本文档与 `auto_test.py` 真实运行输出，无虚构数据。
