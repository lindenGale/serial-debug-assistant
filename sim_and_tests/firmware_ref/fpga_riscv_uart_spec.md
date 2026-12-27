# Artix-7 RISC-V 软核 FPGA UART 对接参考规范 (`fpga_riscv_uart_spec.md`)

> **适用目标**：帮助大一同学在后续电赛/数电课程中，将自己在 Xilinx Artix-7（如 XC7A35T / XC7A100T）上搭建的 **RISC-V 软核** 或 **纯 Verilog 硬件模块** 无缝接入本上位机（**上位机无需修改一行代码**，即插即用实现 4 通道波形绘制、CRC 校验与闭环控制）。

---

## 1. 硬件电气连接与 XDC 约束注意事项

1. **电平安全（极重要！）**：Artix-7 I/O Bank 常用 **`LVCMOS33` (3.3V)** 电平。外接 CH340 / CP2102 / FT232 等 USB 转 TTL 模块时，务必确认跳线帽拨在 **3.3V** 档位，**严禁将 5V TX 直接连入 FPGA 引脚**，否则可能永久烧毁 Bank I/O！
2. **交叉接线与共地**：
   - `FPGA_UART_TX` $\leftrightarrow$ `USB-TTL RXD`
   - `FPGA_UART_RX` $\leftrightarrow$ `USB-TTL TXD`
   - `FPGA_GND` $\leftrightarrow$ `USB-TTL GND`（必须共地，否则电平参考漂移导致满屏乱码）
3. **参考 Vivado XDC 引脚约束片段**（以实际开发板原理图引脚号替换 `A9/B9`）：
   ```tcl
   set_property -dict { PACKAGE_PIN A9 IOSTANDARD LVCMOS33 } [get_ports { uart_tx }];
   set_property -dict { PACKAGE_PIN B9 IOSTANDARD LVCMOS33 PULLUP true } [get_ports { uart_rx }];
   ```
   > 给 `uart_rx` 启用内部上拉 (`PULLUP true`) 可保证未接 USB 线时保持空闲高电平，避免悬空触发虚假起始位与误报帧错误。

---

## 2. 波特率分频器精确计算（以 100 MHz 主时钟为例）

UART 采用异步采样（常见 8N1：1 起始位 + 8 数据位 LSB 先行 + 1 停止位，共 10 bit/字节）。分频周期数公式为：

$$\text{BAUD\_DIV} = \operatorname{round}\left(\frac{F_{\text{clk}}}{\text{Baudrate}}\right)$$

当系统主时钟 $F_{\text{clk}} = 100\text{ MHz}$、目标波特率为 $115200\text{ bps}$ 时：

$$\text{BAUD\_DIV} = \operatorname{round}\left(\frac{100,000,000}{115,200}\right) = \operatorname{round}(868.0556) = \mathbf{868}$$

- 若硬件计数器从 `0` 计到 `BAUD_DIV - 1`，则计数上限为 `867`（每 bit 严格持续 `868` 个时钟周期）。
- 实际波特率：$100,000,000 / 868 \approx \mathbf{115,207.37\text{ bps}}$。
- 相对误差：$\frac{115207.37 - 115200}{115200} \approx \mathbf{+0.0064\%}$（远小于 UART 协议允许的 $\pm 2\%$ 容差，通信极其稳定）。

### 常用波特率分频速查表（$F_{\text{clk}} = 100\text{ MHz}$）

| 目标波特率 (bps) | `BAUD_DIV`（周期数） | 0 基计数上限 (`DIV-1`) | 实际波特率 (bps) | 相对误差 |
|---:|---:|---:|---:|---:|
| `9600` | `10417` | `10416` | `9599.69` | `-0.0032%` |
| `115200` | **`868`** | **`867`** | `115207.37` | **`+0.0064%`** |
| `230400` | `434` | `433` | `230414.75` | `+0.0064%` |
| `460800` | `217` | `216` | `460829.49` | `+0.0064%` |
| `921600` | `109` | `108` | `917431.19` | `-0.4523%` |

---

## 3. RISC-V 软核 MMIO UART 外设寄存器映射表

推荐将 UART 外设挂载到 RISC-V 软核的 Memory-Mapped I/O 总线（如 Wishbone / AXI-Lite / 自定义简化总线），参考基地址 `UART_BASE = 0x1000_0000`（按 32-bit 字对齐）：

| 偏移地址 | 寄存器名 | 读写属性 | 位域定义 | 复位值 | 功能说明 |
|---|---|---|---|---|---|
| `+0x00` | `TX_DATA` | `W` | `[7:0]` `DATA` | `0x0000_0000` | 写入 1 字节到发送移位寄存器/FIFO（写前须检查 `STATUS.TX_FULL == 0`） |
| `+0x04` | `RX_DATA` | `R` | `[7:0]` `DATA` | `0x0000_0000` | 读取最新接收字节（读取后自动清除 `STATUS.RX_VALID` 或弹出 RX FIFO） |
| `+0x08` | `STATUS` | `R` | `[0]` `TX_FULL`<br>`[1]` `RX_VALID`<br>`[2]` `RX_OVERRUN`<br>`[3]` `FRAME_ERR` | `0x0000_0000` | `TX_FULL=1` 表示发送忙/满；`RX_VALID=1` 表示有可读字节；`RX_OVERRUN/FRAME_ERR` 为错误标志 |
| `+0x0C` | `BAUD_DIV` | `R/W` | `[15:0]` `DIV` | `0x0000_0364` (`868`) | 波特率分频周期数，默认 `868`（对应 100 MHz → 115200 bps） |
| `+0x10` | `CTRL` | `R/W` | `[0]` `TX_EN`<br>`[1]` `RX_EN`<br>`[2]` `RX_IRQ_EN` | `0x0000_0003` | 收发使能与接收中断使能 |

> 同步推荐把板载 LED 也映射到简单 MMIO 寄存器（例如 `LED_REG = 0x1000_1000`，`bit[0]` 控制 LED 亮灭），即可直接响应上位机的 `CMD_LED_CTRL (0x01)` 闭环指令！

---

## 4. 裸机 RISC-V C 轮询驱动与协议复用

标准 RISC-V (`RV32I` / `RV32IM`) 原生采用 **小端序 (Little-Endian)**，与本上位机 `PROTOCOL_AND_API.md` 规定的 `<Hffff` 完全一致，无需做大小端翻转。即使你的软核尚未实现 `F` 硬件浮点扩展，也可以通过 GCC 软浮点（`-march=rv32im -mabi=ilp32`）直接产生标准 IEEE-754 单精度 `float` 字节流。

```c
#include <stdint.h>
#include <stdbool.h>
#include <string.h>

#define UART_BASE           0x10000000UL
#define UART_TX_DATA        (*(volatile uint32_t *)(UART_BASE + 0x00UL))
#define UART_RX_DATA        (*(volatile uint32_t *)(UART_BASE + 0x04UL))
#define UART_STATUS         (*(volatile uint32_t *)(UART_BASE + 0x08UL))
#define UART_BAUD_DIV       (*(volatile uint32_t *)(UART_BASE + 0x0CUL))
#define UART_CTRL           (*(volatile uint32_t *)(UART_BASE + 0x10UL))

#define UART_STAT_TX_FULL   (1U << 0)
#define UART_STAT_RX_VALID  (1U << 1)

#define FPGA_LED_REG        (*(volatile uint32_t *)0x10001000UL)

/* 1. 底层轮询收发驱动 */
static inline void uart_init(uint32_t baud_div) {
    UART_BAUD_DIV = baud_div; /* 100MHz -> 115200 传入 868 */
    UART_CTRL     = 0x03U;    /* TX_EN | RX_EN */
}

static inline void uart_putc(uint8_t c) {
    while (UART_STATUS & UART_STAT_TX_FULL) {
        /* 轮询等待发送空闲 */
    }
    UART_TX_DATA = (uint32_t)c;
}

static inline bool uart_getc_nonblock(uint8_t *out) {
    if (UART_STATUS & UART_STAT_RX_VALID) {
        *out = (uint8_t)(UART_RX_DATA & 0xFFU);
        return true;
    }
    return false;
}

static void uart_write_buf(const uint8_t *buf, uint16_t len) {
    for (uint16_t i = 0; i < len; i++) {
        uart_putc(buf[i]);
    }
}

/* 2. 与上位机 100% 一致的 CRC-8/SMBUS (Poly=0x07, Init=0x00) */
uint8_t crc8_smbus(const uint8_t *data, uint16_t len) {
    uint8_t crc = 0x00U;
    for (uint16_t i = 0; i < len; i++) {
        crc ^= data[i];
        for (uint8_t bit = 0; bit < 8; bit++) {
            crc = (crc & 0x80U) ? (uint8_t)((crc << 1) ^ 0x07U)
                                : (uint8_t)(crc << 1);
        }
    }
    return crc;
}

/* 3. 通用二进制帧发送器: [AA 55][type][len][payload][crc8][0D 0A] */
void proto_send_frame(uint8_t frame_type, const uint8_t *payload, uint8_t len) {
    uint8_t frame[247];
    frame[0] = 0xAAU;
    frame[1] = 0x55U;
    frame[2] = frame_type;
    frame[3] = len;
    if (len > 0U && payload != NULL) {
        memcpy(&frame[4], payload, len);
    }
    frame[4U + len] = crc8_smbus(&frame[2], (uint16_t)(len + 2U));
    frame[5U + len] = 0x0DU;
    frame[6U + len] = 0x0AU;
    uart_write_buf(frame, (uint16_t)(len + 7U));
}

/* 4. 发送 4 通道波形帧 (FrameType=0x02, 载荷 18B, 总长 25B) */
void rv32_send_sensor_4ch(uint16_t seq, float ch1, float ch2, float ch3, float ch4) {
    uint8_t payload[18];
    memcpy(&payload[0],  &seq, 2U);
    memcpy(&payload[2],  &ch1, 4U);
    memcpy(&payload[6],  &ch2, 4U);
    memcpy(&payload[10], &ch3, 4U);
    memcpy(&payload[14], &ch4, 4U);
    proto_send_frame(0x02U, payload, 18U);
}

/* 5. 响应上位机 LED 控制（含 BLINK 周期闪烁）与 PING 测延迟的极简入口 */
static uint8_t  g_led_mode = 0U;              /* 0=OFF, 1=ON, 3=BLINK */
static uint32_t g_led_blink_period_ms = 500U; /* BLINK 翻转周期 (ms, 下限 50ms) */
static uint32_t g_led_last_blink_ms = 0U;
static bool     g_led_blink_rearm = false;

void rv32_handle_cmd(uint8_t frame_type, const uint8_t *payload, uint8_t len) {
    if (frame_type == 0x01U && len == 2U) {         /* CMD_LED_CTRL */
        uint8_t action = payload[0];
        uint8_t cur = (uint8_t)(FPGA_LED_REG & 0x1U);
        uint8_t next = cur;

        if (action == 0U) {                         /* OFF */
            next = 0U;
            g_led_mode = 0U;
        } else if (action == 1U) {                  /* ON */
            next = 1U;
            g_led_mode = 1U;
        } else if (action == 2U) {                  /* TOGGLE */
            next = (uint8_t)(cur ^ 1U);
            g_led_mode = next ? 1U : 0U;
        } else if (action == 3U) {                  /* BLINK */
            uint32_t period_ms = (payload[1] == 0U) ? 500U : ((uint32_t)payload[1] * 10U);
            if (period_ms < 50U) {
                period_ms = 50U;
            }
            g_led_blink_period_ms = period_ms;
            g_led_mode = 3U;
            g_led_blink_rearm = true;
            next = 1U;
        }

        FPGA_LED_REG = next;
        uint8_t rsp[2] = { next, g_led_mode };
        proto_send_frame(0x81U, rsp, 2U);           /* RSP_LED_STATE */
    } else if (frame_type == 0x04U && len == 4U) {  /* CMD_PING */
        proto_send_frame(0x84U, payload, 4U);       /* RSP_PONG 原样回显 */
    }
}

/* 6. 在裸机主循环中周期调用（传入系统毫秒计时 now_ms），驱动 LED BLINK 翻转并回执 */
void rv32_led_blink_tick(uint32_t now_ms) {
    if (g_led_mode != 3U) {
        return;
    }
    if (g_led_blink_rearm) {
        g_led_last_blink_ms = now_ms;
        g_led_blink_rearm = false;
        return;
    }
    uint32_t half_period = (g_led_blink_period_ms >= 2U) ? (g_led_blink_period_ms / 2U) : 1U;
    if ((uint32_t)(now_ms - g_led_last_blink_ms) >= half_period) {
        g_led_last_blink_ms = now_ms;
        uint8_t next = (uint8_t)((FPGA_LED_REG & 0x1U) ^ 1U);
        FPGA_LED_REG = next;
        uint8_t rsp[2] = { next, 3U };
        proto_send_frame(0x81U, rsp, 2U);           /* RSP_LED_STATE (mode=3) */
    }
}
```

---

## 5. 纯 Verilog 硬件组帧与 CRC-8 发送状态机（无需 CPU 也可直连示波器）

如果你的 FPGA 实验暂时没有启动 RISC-V CPU，只是想把 FPGA 内部的 ADC 采样值、DDS 波形或电机转速实时推送到本上位机的 4 通道示波器，可以直接实例化下面的纯硬件状态机。

### 5.1 硬件发送 FSM 状态转换图

```mermaid
stateDiagram-v2
    [*] --> S_IDLE
    S_IDLE --> S_HDR0 : start_pulse == 1\n(锁存 seq 与 4x32bit 通道, crc=0x00)
    S_HDR0 --> S_HDR1 : 发送 0xAA (不入 CRC)
    S_HDR1 --> S_TYPE : 发送 0x55 (不入 CRC)
    S_TYPE --> S_LEN  : 发送 0x02 (更新 CRC)
    S_LEN  --> S_PAY  : 发送 0x12 (更新 CRC, idx=0)
    S_PAY  --> S_PAY  : idx < 17 (逐字节发 payload[idx], 更新 CRC)
    S_PAY  --> S_CRC  : idx == 17 (发完最后 1B payload, 更新 CRC)
    S_CRC  --> S_TAIL0: 发送 crc_reg
    S_TAIL0 --> S_TAIL1: 发送 0x0D
    S_TAIL1 --> S_IDLE : 发送 0x0A (frame_done=1)
```

### 5.2 可综合 Verilog-2001 参考实现 (`uart_sensor_frame_tx.v`)

```verilog
`timescale 1ns / 1ps
// ============================================================================
// 模块名称: uart_sensor_frame_tx
// 功能描述: 将 16-bit 帧序号 + 4 路 IEEE-754 32-bit 通道数据自动打包为
//           L1-PC-024 协议 25 字节 DATA_SENSOR_4CH 二进制帧并通过 uart_tx 发出
// 协议对齐: 0xAA 0x55 0x02 0x12 [seq_lo seq_hi ch1..ch4(小端)] [CRC8] 0x0D 0x0A
// ============================================================================
module uart_sensor_frame_tx (
    input  wire        clk,          // 系统时钟（如 100 MHz）
    input  wire        rst_n,        // 低有效异步/同步复位

    // 上游数据接口（拉高 start 1 拍启动一帧发送）
    input  wire        start,
    input  wire [15:0] seq_in,
    input  wire [31:0] ch1_ieee754,
    input  wire [31:0] ch2_ieee754,
    input  wire [31:0] ch3_ieee754,
    input  wire [31:0] ch4_ieee754,
    output wire        busy,

    // 对接底层 uart_tx 模块的握手接口 (valid / ready)
    output reg         tx_valid,
    output reg  [7:0]  tx_data,
    input  wire        tx_ready      // uart_tx 空闲可接收新字节时为 1
);

    // ------------------------------------------------------------------------
    // CRC-8/SMBUS (Poly = 8'h07) 单拍组合逻辑字节更新函数
    // 与 Python/C 的 crc8_smbus() 逐位等价
    // ------------------------------------------------------------------------
    function [7:0] crc8_update;
        input [7:0] crc_in;
        input [7:0] data_byte;
        reg   [7:0] c;
        integer     k;
        begin
            c = crc_in ^ data_byte;
            for (k = 0; k < 8; k = k + 1) begin
                if (c[7])
                    c = {c[6:0], 1'b0} ^ 8'h07;
                else
                    c = {c[6:0], 1'b0};
            end
            crc8_update = c;
        end
    endfunction

    // FSM 状态编码
    localparam [3:0]
        S_IDLE  = 4'd0,
        S_HDR0  = 4'd1,
        S_HDR1  = 4'd2,
        S_TYPE  = 4'd3,
        S_LEN   = 4'd4,
        S_PAY   = 4'd5,
        S_CRC   = 4'd6,
        S_TAIL0 = 4'd7,
        S_TAIL1 = 4'd8;

    reg [3:0]   state;
    reg [4:0]   pay_idx;            // 0 .. 17 共 18 字节载荷
    reg [7:0]   crc_reg;
    reg [143:0] payload_shift;      // 18 Bytes 小端拼接: {ch4, ch3, ch2, ch1, seq}

    assign busy = (state != S_IDLE);

    // 每次握手成功 (tx_valid && tx_ready) 时推进到下一字节
    wire fire = tx_valid && tx_ready;

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            state         <= S_IDLE;
            pay_idx       <= 5'd0;
            crc_reg       <= 8'h00;
            payload_shift <= 144'd0;
            tx_valid      <= 1'b0;
            tx_data       <= 8'h00;
        end else begin
            case (state)
                S_IDLE: begin
                    tx_valid <= 1'b0;
                    if (start) begin
                        // 小端序排列：最低字节 payload_shift[7:0] 最先发出 (seq[7:0])
                        payload_shift <= {ch4_ieee754, ch3_ieee754, ch2_ieee754, ch1_ieee754, seq_in};
                        crc_reg       <= 8'h00;
                        pay_idx       <= 5'd0;
                        tx_data       <= 8'hAA;
                        tx_valid      <= 1'b1;
                        state         <= S_HDR0;
                    end
                end

                S_HDR0: if (fire) begin
                    tx_data <= 8'h55;
                    state   <= S_HDR1;
                end

                S_HDR1: if (fire) begin
                    tx_data <= 8'h02; // FrameType = DATA_SENSOR_4CH
                    state   <= S_TYPE;
                end

                S_TYPE: if (fire) begin
                    crc_reg <= crc8_update(crc_reg, 8'h02);
                    tx_data <= 8'h12; // Length = 18 Bytes
                    state   <= S_LEN;
                end

                S_LEN: if (fire) begin
                    crc_reg <= crc8_update(crc_reg, 8'h12);
                    tx_data <= payload_shift[7:0];
                    state   <= S_PAY;
                end

                S_PAY: if (fire) begin
                    crc_reg       <= crc8_update(crc_reg, payload_shift[7:0]);
                    payload_shift <= {8'h00, payload_shift[143:8]};
                    if (pay_idx == 5'd17) begin
                        // 注意：此时 tx_data 将在下一个时钟装入刚更新完的 CRC
                        // 因此直接用组合逻辑表达式计算最终 CRC 避免多等 1 拍
                        tx_data <= crc8_update(crc_reg, payload_shift[7:0]);
                        state   <= S_CRC;
                    end else begin
                        pay_idx <= pay_idx + 5'd1;
                        tx_data <= payload_shift[15:8]; // 下一字节
                    end
                end

                S_CRC: if (fire) begin
                    tx_data <= 8'h0D; // Tail 0 ('\r')
                    state   <= S_TAIL0;
                end

                S_TAIL0: if (fire) begin
                    tx_data <= 8'h0A; // Tail 1 ('\n')
                    state   <= S_TAIL1;
                end

                S_TAIL1: if (fire) begin
                    tx_valid <= 1'b0;
                    state    <= S_IDLE;
                end

                default: begin
                    state    <= S_IDLE;
                    tx_valid <= 1'b0;
                end
            endcase
        end
    end
endmodule
```

### 5.3 Vivado 仿真黄金向量自检清单

在 Vivado Testbench 中给 `uart_sensor_frame_tx` 输入以下黄金向量 2（对齐 `PROTOCOL_AND_API.md` 3.4 节）：
- `seq_in      = 16'h0001`（`seq = 1`）
- `ch1_ieee754 = 32'h41CC_0000`（`25.5`）
- `ch2_ieee754 = 32'h4053_3333`（`3.3`）
- `ch3_ieee754 = 32'h4496_0000`（`1200.0`）
- `ch4_ieee754 = 32'hBFA0_0000`（`-1.25`）

检查仿真波形中连续 25 次 `tx_valid && tx_ready` 输出的 `tx_data`，必须逐字节等于：
```text
AA 55 02 12 01 00 00 00 CC 41 33 33 53 40 00 00 96 44 00 00 A0 BF 78 0D 0A
```
只要第 23 个字节（`S_CRC` 状态）实测为 **`8'h78`**，即可 100% 确定你的 FPGA 硬件组帧与 CRC-8 校验逻辑和上位机完全对齐！
