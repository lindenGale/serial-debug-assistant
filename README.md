# L1-PC-024《串口调试助手上位机》


---
## 1. 项目简介

在单片机（CH32 / STM32）、**Espressif ESP32 全系列 / ESP8266（含 WROOM、S2、S3、C2/C3/C5/C6/C61、H2、P4 与 ESP-12F）** 与 FPGA（如自研 Artix-7 RISC-V 软核）开发调试中，串口（UART）是最直接、最可靠的“人机对话窗口”。本项目基于 **Python 3.15 + 原生 Tkinter/ttk（Anthropic / Claude 品牌双主题：暖象牙浅色 `#F0EEE6`/`#FAF9F5` + 暖石板深色 `#141413`/`#1F1E1D`，支持 Windows 系统深色模式实时自动跟随与手动热切换）+ 100% 无衬线字体体系（`Noto Sans SC Medium` / `Noto Sans SC` / `Poppins Medium`）+ 启用 Windows Per-Monitor V2 高分屏感知，启动时按当前屏幕 DPI（100%~250%）自适应缩放 + 自绘高帧率 `Canvas` 示波器 + Pillow 离屏渲染 + pySerial**，从零打造了一款无需编译任何 C++ 扩展、**零编译即装即用（窗口冷/暖初始化约 `0.5~1.2s`）**、且自带 **内置虚拟单片机 (`VIRTUAL-MCU`)** 的串口调试助手上位机。

无论你手边**有没有实物单片机或 USB 转 TTL 模块**，都可以一键连接内置虚拟单片机，完整体验 **LED 闭环控制、PING 延迟测速、4 通道实时波形绘图、归一化同屏对比、CRC 错帧/丢包/波特率失配故障注入、日志与波形 CSV 导出及倍速拖拽回放**；当你拿到 CH32、ESP32 全系列 / ESP-12F 开发板或写出自己的 Artix-7 RISC-V FPGA UART 外设后，无需修改上位机一行代码即可直接对接实测。

---

## 2. 全功能清单

### 必做基础功能
- [x] **主界面与串口管理**：自动扫描/刷新本机物理 COM 口与虚拟端口（`VIRTUAL-MCU` 置顶）、波特率预设（含 `74880` / `9600 ~ 921600` / `1500000` / `2000000`）与自定义输入、数据位/校验位/停止位配置、`RTS/CTS` 与三态 `DTR/RTS`（默认 `None` 不误触复位）、一键打开/关闭、热拔插自动重连、红绿灰状态指示灯、TX/RX 字节统计。
- [x] **数据接收与无损保存**：支持 **文本（UTF-8 / GBK 无损切换）** 与 **HEX** 显示模式、每条数据毫秒级时间戳（如 `14:23:05.128`）、清空接收区、暂停自动滚屏（视口严格冻结）、双层有界缓存架构（`5,200` 行 UI 视口环 + `100,000` 条 / `32 MB` `raw_bytes` 无损会话缓存）、`Ctrl+F` 全缓存搜索（`150 ms` 输入防抖）与方向过滤（`全部 / 仅RX / 仅TX`）、一键原子导出 `.txt` 与 Excel 兼容 `.csv`（UTF-8-SIG + CSV 公式注入防护）。
- [x] **数据发送与定时校验**：支持手动发送、可调间隔（ms）定时循环发送、文本/HEX 发送切换、可选自动追加 `\r\n`、**严格正则 HEX 校验（拦截奇数位/非法字符并给出中文定位提示）**、快捷指令预设栏（含自定义持久化槽位与 `ESP-AT` 快捷指令下拉菜单）。
- [x] **下位机闭环控制与数据采集**：一键控制下位机 LED（开/关/翻转/闪烁与周期调节）并实时回显 `RSP_LED_STATE` 闭环状态；`PING` 一键测链路往返延迟（RTT）；4 通道传感器实时数字仪表与阈值越限告警；配套内置虚拟单片机 + CH32 C 语言固件参考 + Artix-7 RISC-V FPGA UART 对接规范。
- [x] **ESP32 全系列 & ESP8266 / ESP-12F 专项支持**：
  - 自动识别 Espressif 原生 USB（`VID:0x303A`：S2/S3/C3/C5/C6/H2/P4/TinyUSB）与常见 USB-UART 桥接芯片（CP210x / CH340 / CH9102 / CH343 / FTDI / PL2303）；
  - **一键「ESP 复位运行」与「进下载模式」**，支持 `自动识别` / `经典串口桥 (DTR/RTS)` / `原生 USB-Serial/JTAG`（含 Windows `usbser.sys` CDC 刷新与重枚举容错）；
  - **ESP-IDF ANSI 彩色日志**终端无损着色渲染（含复合/扩展 SGR、非颜色 CSI/OSC 剥离，TXT/CSV 导出自动纯净去转义符且不误判为乱码），实时识别 ROM 启动芯片型号、`Waiting for Download`、Brownout 欠压、Guru Meditation Panic 与 WDT 复位。
- [x] **实时多通道曲线绘制**：支持暂停/继续、左右平移回看（10,000 点缓冲）、自动 Y 轴缩放 / 手动 Y 轴范围、多量纲 **0~100% 归一化同屏对比**、窗口点数切换、流式直写 CSV 录制、清空曲线、**Pillow 离屏高质量 PNG 截图导出**（含中文图例与坐标网格，永不黑屏）。
- [x] **全套工程与答辩文档**：[README.md](README.md)、[PROTOCOL_AND_API.md](PROTOCOL_AND_API.md)、[项目交接文档.md](项目交接文档.md) 与自动化实测报告 [test_report.md](sim_and_tests/test_report.md)。

### 进阶加分功能
- [x] **抗干扰二进制通信协议 + CSV 混流解析**：采用 `0xAA 0x55` 帧头 + `frame_type` + `length` + 小端序 `payload` + `CRC-8/SMBUS (Poly=0x07)` + `0x0D 0x0A` 帧尾，支持粘包/断包状态机恢复、兼容 `printf` 裸 CSV 与 `CH:`/`DATA:` 文本行，界面实时统计**有效帧数、CRC 错帧数与基于 `uint16` 序列号的精确丢帧率**。
- [x] **4 通道独立示波器**：温度（℃）、电压（V）、转速（RPM）、自定义 CH4 四路 Anthropic 品牌配色（Clay `#D97757` / Sky `#6A9BCC` / Olive `#788C5D` / Fig `#C46686`）绘制，支持单通道勾选显隐、实时数字图例与帧率（FPS）监测。
- [x] **波形录制与倍速回放**：支持将采集波形保存为带元数据头的 `.csv`，重新加载后支持 **播放/暂停、`0.25x ~ 4.0x` 倍速调节、进度条双向拖拽** 复盘历史曲线。
- [x] **全自动验证与压力测试脚本**：运行 `sim_and_tests/auto_test.py` 一键完成 6 组黄金协议向量校验、5 大避坑防线验证、虚拟单片机闭环测试、高频吞吐压测与 Canvas 渲染 FPS 实测，自动生成 `test_report.json` 与 `test_report.md`。

### 避坑
- [x] **防坑 1（串口占用/热拔插崩溃）**：`SerialOperationError` 结构化异常翻译（`WRITE_TIMEOUT` 仅提示不误关串口）+ 守护读线程优雅收尾 + 友好中文弹窗与自动刷新重连。
- [x] **防坑 2（波特率失配满屏乱码）**：`BaudMismatchDetector` 滑动窗口检测（`\ufffd`/控制字符/连续同步错帧）触发顶部燕麦+陶土色（Oat `#E3DACC` + Clay `#D97757`）告警条与排查建议。
- [x] **防坑 3（高速数据丢帧与界面卡死）**：独立守护读线程 + **`collections.deque` + `threading.Lock` 有界事件队列（上限 4096）**（常规背压原地淘汰最旧低优事件保证高优事件队首 FIFO 保序，极端全高优饱和边界亦保持非阻塞有界，并基于 `session_id` 隔离跨会话旧事件）+ 主线程 `after(10ms)` 批量拉取 + Canvas `coords()` 原地更新。
- [x] **防坑 4（UTF-8/GBK 跨包拆字乱码）**：`IncrementalTextDecoder` 跨分包有状态解码 + 基于 `LogRecord.raw_bytes` 全量无损切换编码（含 `export_logs_csv` 跨包汉字零 `\ufffd`）。
- [x] **防坑 5（HEX/文本混淆与非法发送）**：`LogRecord.raw_bytes` 单一数据源无损互转 + `validate_hex_string()` 严格正则拦截错误输入。

### 自动化验收与压力实测亮点（[`sim_and_tests/test_report.md`](sim_and_tests/test_report.md)，`2026-11-24 18:22:46` 模拟回归）
- **用例通过率**：**`28 / 28 PASS`**（`0 FAIL / 0 SKIP`，总耗时 `14,199.0 ms` / `14.20 s`，`0` 线程泄漏，`0` 临时文件残留）
- **协议极限解析**：**`395,571.2 帧/s`**（`9,657.5 KiB/s`，`1 KiB = 1024 B`，达到 `921600 bps` 物理串口理论极限 `92.16 KB/s = 90.0 KiB/s` 的 **107.3 倍**），6/6 黄金向量、1B 断包、100 帧粘包、`>64 KB`（`100,000 B` / `4,000` 帧）单次喂入及 `DATA_TEXT_LOG` 含 CSV 断包 0 误差
- **端到端高频吞吐**：`1000 Hz` 虚拟 MCU 持续 `5,001` 帧（`5.00 s`）实测 **`999.8 帧/s`**（`24.42 KiB/s`），丢帧率 **`0.0%`**；有界队列(`16`)满载非阻塞丢弃 `187` 条低优事件且高优事件队首严格 FIFO 保序，`close()` 仅 **`0.33 ms`**
- **闭环延迟、双窗口渲染与全系列回归**：20 轮 `PING` 内置虚拟 MCU 进程内异步环回平均 RTT **`1.067 ms`**（min `0.874 ms` / P95 `1.182 ms` / max `1.226 ms`）；4 通道 Canvas 图元坐标更新吞吐：**300点默认窗 `1,437.1 FPS`（单帧 `0.70 ms`） / 1000点满窗 `796.5 FPS`（单帧 `1.26 ms`）**；终端 `5,000×4KB (20 MB)` O(Window) 尾部重绘仅 **`23.26 ms`（文本）/ `28.30 ms`（HEX）**；Pillow 离屏 PNG `1280×640`（`57,805 B`）与 `T21`~`T28`（模拟回归加固、热拔插/三态 DTR、ESP32 全系列支持与综合回归）全部通过

---

## 3. 30 秒极速启动

### 环境要求
- **操作系统**：Windows 10 / 11 (64-bit)
- **Python 版本**：**`Python 3.15.1` 实测验证**（推荐 Python `3.10+`，一键启动脚本下限探测 `3.8+`）
- **最小依赖**（纯 Python + 预编译轮子，**零 C++ 编译**）：`pyserial>=3.5,<4.0`、`Pillow>=10.0.0`

### 通用启动方式（适用于任意已配置好 Python 环境的电脑）
1. **方式一（最推荐，小白一键启动）**：直接双击项目根目录的 **`启动上位机.bat`**。
2. **方式二（标准命令行启动）**：
   ```powershell
   # 首次安装依赖（如尚未安装）
   py -3 -m pip install -r requirements.txt    # 或 python -m pip install -r requirements.txt

   # 启动上位机图形界面
   py -3 app.py                                # 或 python app.py

   # 运行自动化验收与压力测试脚本
   py -3 -m sim_and_tests.auto_test            # 或 python -m sim_and_tests.auto_test
   ```

### 本机验证环境路径（开发验收机专用）
> **提示**：部分 Windows 机器中裸命令 `python` 可能默认指向微软应用商店空壳存根（WindowsApps stub）。若遇到该情况，请优先双击 `启动上位机.bat`，或在终端显式指定本机已验证解释器完整路径：
```powershell
# 安装依赖
C:\Users\ThinkBook\AppData\Local\Programs\Python\Python315\python.exe -m pip install -r requirements.txt

# 启动上位机图形界面
C:\Users\ThinkBook\AppData\Local\Programs\Python\Python315\python.exe app.py

# 运行 28 项自动化验收与压力测试脚本
C:\Users\ThinkBook\AppData\Local\Programs\Python\Python315\python.exe -m sim_and_tests.auto_test
```

---

## 4. 项目目录与文档导航

```text
L1-PC-024_串口调试助手上位机/
├── README.md                              ← 你在这里：项目总览与极速入口
├── 项目交接文档.md                        ← 架构约束、模块清单、关键设计备忘与接手指南
├── PROTOCOL_AND_API.md                    ← 冻结技术选型、帧协议、6组黄金向量与模块API契约
├── requirements.txt                       ← 最小依赖清单（pyserial + Pillow）
├── app.py                                 ← 主程序入口（高DPI适配 + 虚拟MCU注册）
├── 启动上位机.bat                         ← Windows 一键启动脚本
├── core/                                  ← 核心引擎（模型/编解码/ESP32支持/协议/多线程串口/录制回放/配置）
├── ui/                                    ← 图形界面（主题/4通道Canvas示波器/控制/设备/终端/主窗体）
├── docs/                                  ← 使用说明、设计报告与实验数据、复盘避坑、答辩导读
└── sim_and_tests/                         ← 虚拟单片机、自动化压测脚本（T01~T28）、CH32与FPGA固件参考

```

> 配套学习与答辩文档：[使用说明](docs/README_使用说明.md) · [设计报告与实验数据记录表](docs/设计报告与实验数据记录表.md) · [项目复盘与避坑记录](docs/项目复盘与避坑记录.md) · [大一萌新答辩导读](docs/大一萌新答辩导读.md)

