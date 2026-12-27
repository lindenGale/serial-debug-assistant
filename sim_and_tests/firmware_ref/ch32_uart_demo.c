/**
 * @file    ch32_uart_demo.c
 * @brief   L1-PC-024《串口调试助手上位机》CH32V307 / CH32V203 下位机标准 C 参考固件
 * @details
 *   1. 与上位机 `PROTOCOL_AND_API.md` 第 3 节协议 100% 对齐：
 *      - 二进制帧格式: [0xAA][0x55][frame_type][length][payload...][crc8][0x0D][0x0A]
 *      - 校验算法: CRC-8/SMBUS (Poly=0x07, Init=0x00, 校验范围=[frame_type, length, payload...])
 *      - 字节序: 小端序 (Little-Endian)，CH32 RISC-V 原生小端，float 直接 IEEE-754 4 字节拷贝
 *   2. 完整实现双向闭环功能：
 *      - 接收上位机 `CMD_LED_CTRL (0x01)` 控制板载 LED（灭/亮/翻转/非阻塞定时闪烁），并回复 `RSP_LED_STATE (0x81)`
 *      - 接收上位机 `CMD_PING (0x04)` 立即回复 `RSP_PONG (0x84)` 供上位机精确测量 RTT
 *      - 接收上位机 `CMD_SET_RATE (0x05)` 动态修改传感器采样上报频率（1..1000 Hz）
 *      - 周期发送 4 通道 `DATA_SENSOR_4CH (0x02)` 波形数据（或通过 USE_CSV_MODE 一键切换为 printf CSV 文本模式）
 *   3. 硬件接线指南（USB 转 TTL，如 CH340/CP2102）：
 *      - 单片机 PA9  (USART1_TX)  <--->  USB-TTL RXD
 *      - 单片机 PA10 (USART1_RX)  <--->  USB-TTL TXD
 *      - 单片机 GND               <--->  USB-TTL GND（务必共地！）
 *      - 板载 LED: 默认配置为 PA0（常见 CH32 开发板也可按需改为 PC13 / PB0）
 *      - 串口参数: 115200 bps, 8 数据位, 无校验, 1 停止位 (8N1)
 *
 * @note
 *   1. 本文件基于 WCH 官方标准外设库 (ch32v30x.h / ch32v20x.h) 编写，逻辑简洁清晰，
 *      大一同学可直接在 MounRiver Studio (MRS) 工程中替换 `main.c` 或按注释微调引脚即可运行。
 *   2. 【带宽与采样率上限提示】在 115200 bps (8N1, 10 bit/Byte) 下，1 帧 25 字节
 *      DATA_SENSOR_4CH 的串口线上耗时约 25 * 10 / 115200 ≈ 2.17 ms（理论极限约 ~460 Hz）。
 *      由于本示例采用阻塞轮询发送 (usart1_send_bytes)，115200 bps 下建议将上报频率控制在
 *      <= 200 Hz（为命令接收与 LED 逻辑留足 CPU 余量）；若需更高频率（如 500~1000 Hz），
 *      请将波特率提高至 921600 bps 并改为 USART TX DMA 发送。
 *   3. 【MounRiver Studio / newlib-nano 浮点打印提示】若开启 `#define USE_CSV_MODE 1`，
 *      newlib-nano 默认关闭 printf/snprintf 浮点支持，请在 MRS 工程 Linker Miscellaneous
 *      中添加 `-u _printf_float` 链接选项（或将浮点改写为定点整数拆分打印，如 `int_part, frac_part`），
 *      否则 `snprintf("%.2f", ...)` 将输出空白或异常字符串。
 */

#include <stdint.h>
#include <stdbool.h>
#include <string.h>
#include <stdio.h>
#include <math.h>

/* 根据实际芯片选择对应 WCH 标准外设库头文件（CH32V307 用 ch32v30x.h，CH32V203 用 ch32v20x.h） */
#include "ch32v30x.h"

/* ========================================================================== */
/* 一、编译期模式开关与硬件引脚配置                                             */
/* ========================================================================== */

/**
 * 置 0: 使用高可靠二进制协议 (0xAA 0x55 ... CRC8 0x0D 0x0A)，支持精确丢帧率统计与 CRC 防错
 * 置 1: 切换为最简兼容文本 CSV 模式 ("25.50,3.30,1200.0,-1.25\r\n")，适合初学 printf 调试
 *       注意：在 MounRiver Studio / newlib-nano 下开启 USE_CSV_MODE 1 时，需在链接参数中
 *       添加 `-u _printf_float`（或改用定点整数格式化），确保 snprintf("%.2f", ...) 正常打印浮点。
 */
#define USE_CSV_MODE            0

/* 115200 bps (8N1) 下 25B 波形帧线上耗时 ~2.17 ms (理论上限 ~460 Hz)；阻塞 TX 推荐 <= 200 Hz，更高请用 DMA / 921600 bps */
#define UART_BAUDRATE           115200U
#define LED_GPIO_PORT           GPIOA
#define LED_GPIO_PIN            GPIO_Pin_0
#define LED_GPIO_CLK            RCC_APB2Periph_GPIOA
#define LED_ACTIVE_LOW          0   /* 若开发板 LED 为低电平点亮（如常见 PC13），请改为 1 */

/* ========================================================================== */
/* 二、通信协议常量定义（严格对齐 PROTOCOL_AND_API.md 第 3 节）                 */
/* ========================================================================== */

#define PROTO_HDR_0             0xAAU
#define PROTO_HDR_1             0x55U
#define PROTO_TAIL_0            0x0DU
#define PROTO_TAIL_1            0x0AU
#define PROTO_MAX_PAYLOAD       240U

/* 帧类型 ID */
#define FRAME_CMD_LED_CTRL      0x01U   /* PC -> MCU: <BB (action, blink_period_x10ms) */
#define FRAME_DATA_SENSOR_4CH   0x02U   /* MCU -> PC: <Hffff (seq, ch1, ch2, ch3, ch4) */
#define FRAME_CMD_PING          0x04U   /* PC -> MCU: <I (ping_id) */
#define FRAME_CMD_SET_RATE      0x05U   /* PC -> MCU: <H (rate_hz, 1..1000) */
#define FRAME_DATA_TEXT_LOG     0x10U   /* 双向: UTF-8 调试文本 */
#define FRAME_RSP_LED_STATE     0x81U   /* MCU -> PC: <BB (led_on, mode) */
#define FRAME_RSP_PONG          0x84U   /* MCU -> PC: <I (ping_id) */

/* LED 动作与模式枚举 */
#define LED_ACT_OFF             0U
#define LED_ACT_ON              1U
#define LED_ACT_TOGGLE          2U
#define LED_ACT_BLINK           3U

#define LED_MODE_OFF            0U
#define LED_MODE_ON             1U
#define LED_MODE_BLINK          3U

/* ========================================================================== */
/* 三、系统毫秒时钟与环形接收缓冲区（ISR 与主循环无锁解耦）                      */
/* ========================================================================== */

static volatile uint32_t g_tick_ms = 0;

/* 256 字节环形缓冲（容量为 2 的幂，利用位与运算高效回绕，避免在中断里解析复杂协议） */
#define RX_RING_SIZE            256U
#define RX_RING_MASK            (RX_RING_SIZE - 1U)

static volatile uint8_t  g_rx_ring[RX_RING_SIZE];
static volatile uint16_t g_rx_head = 0;
static volatile uint16_t g_rx_tail = 0;

static inline bool rx_ring_push(uint8_t byte) {
    uint16_t next = (uint16_t)((g_rx_head + 1U) & RX_RING_MASK);
    if (next == g_rx_tail) {
        return false; /* 缓冲区满，丢弃避免覆盖未读数据 */
    }
    g_rx_ring[g_rx_head] = byte;
    g_rx_head = next;
    return true;
}

static inline bool rx_ring_pop(uint8_t *out_byte) {
    if (g_rx_head == g_rx_tail) {
        return false;
    }
    *out_byte = g_rx_ring[g_rx_tail];
    g_rx_tail = (uint16_t)((g_rx_tail + 1U) & RX_RING_MASK);
    return true;
}

/* ========================================================================== */
/* 四、CRC-8/SMBUS 校验函数（标准测试向量: crc8("123456789", 9) == 0xF4）       */
/* ========================================================================== */

uint8_t crc8_smbus(const uint8_t *data, uint16_t len) {
    uint8_t crc = 0x00U;
    for (uint16_t i = 0; i < len; i++) {
        crc ^= data[i];
        for (uint8_t bit = 0; bit < 8; bit++) {
            if (crc & 0x80U) {
                crc = (uint8_t)((crc << 1) ^ 0x07U);
            } else {
                crc = (uint8_t)(crc << 1);
            }
        }
    }
    return crc;
}

/* ========================================================================== */
/* 五、底层硬件驱动：GPIO LED、SysTick 1ms 定时、USART1 收发                    */
/* ========================================================================== */

static uint8_t  g_led_on = 0U;
static uint8_t  g_led_mode = LED_MODE_OFF;
static uint32_t g_blink_half_period_ms = 250U;
static uint32_t g_last_blink_ms = 0U;

static uint16_t g_sample_rate_hz = 50U;
static uint32_t g_sample_period_ms = 20U;
static uint16_t g_sensor_seq = 0U;

static void led_hw_set(uint8_t on) {
    g_led_on = (on != 0U) ? 1U : 0U;
#if LED_ACTIVE_LOW
    GPIO_WriteBit(LED_GPIO_PORT, LED_GPIO_PIN, g_led_on ? Bit_RESET : Bit_SET);
#else
    GPIO_WriteBit(LED_GPIO_PORT, LED_GPIO_PIN, g_led_on ? Bit_SET : Bit_RESET);
#endif
}

static void led_gpio_init(void) {
    GPIO_InitTypeDef gpio = {0};
    RCC_APB2PeriphClockCmd(LED_GPIO_CLK, ENABLE);
    gpio.GPIO_Pin   = LED_GPIO_PIN;
    gpio.GPIO_Mode  = GPIO_Mode_Out_PP;
    gpio.GPIO_Speed = GPIO_Speed_50MHz;
    GPIO_Init(LED_GPIO_PORT, &gpio);
    led_hw_set(0U);
}

static void systick_1ms_init(void) {
    /* CH32V30x PFIC SysTick 1ms 中断初始化 */
    SysTick->SR   = 0;
    SysTick->CMP  = (SystemCoreClock / 8000U) - 1U; /* HCLK/8 模式下 1ms 周期 */
    SysTick->CNT  = 0;
    SysTick->CTLR = 0x0000000BU;                    /* 使能计数、中断与自动重载 */
    NVIC_EnableIRQ(SysTicK_IRQn);
}

static void usart1_init(uint32_t baudrate) {
    GPIO_InitTypeDef  gpio  = {0};
    USART_InitTypeDef usart = {0};
    NVIC_InitTypeDef  nvic  = {0};

    RCC_APB2PeriphClockCmd(RCC_APB2Periph_USART1 | RCC_APB2Periph_GPIOA, ENABLE);

    /* PA9: USART1_TX 复用推挽输出 */
    gpio.GPIO_Pin   = GPIO_Pin_9;
    gpio.GPIO_Speed = GPIO_Speed_50MHz;
    gpio.GPIO_Mode  = GPIO_Mode_AF_PP;
    GPIO_Init(GPIOA, &gpio);

    /* PA10: USART1_RX 浮空/上拉输入 */
    gpio.GPIO_Pin   = GPIO_Pin_10;
    gpio.GPIO_Mode  = GPIO_Mode_IN_FLOATING;
    GPIO_Init(GPIOA, &gpio);

    usart.USART_BaudRate            = baudrate;
    usart.USART_WordLength          = USART_WordLength_8b;
    usart.USART_StopBits            = USART_StopBits_1;
    usart.USART_Parity              = USART_Parity_No;
    usart.USART_HardwareFlowControl = USART_HardwareFlowControl_None;
    usart.USART_Mode                = USART_Mode_Tx | USART_Mode_Rx;
    USART_Init(USART1, &usart);

    /* 使能接收非空中断 (RXNE) */
    USART_ITConfig(USART1, USART_IT_RXNE, ENABLE);

    nvic.NVIC_IRQChannel                   = USART1_IRQn;
    nvic.NVIC_IRQChannelPreemptionPriority = 1;
    nvic.NVIC_IRQChannelSubPriority        = 1;
    nvic.NVIC_IRQChannelCmd                = ENABLE;
    NVIC_Init(&nvic);

    USART_Cmd(USART1, ENABLE);
}

static void usart1_send_bytes(const uint8_t *buf, uint16_t len) {
    for (uint16_t i = 0; i < len; i++) {
        while (USART_GetFlagStatus(USART1, USART_FLAG_TXE) == RESET) {
            /* 等待发送数据寄存器空 */
        }
        USART_SendData(USART1, buf[i]);
    }
}

/* 中断服务函数：仅做最轻量的入队与计时操作 */
void SysTick_Handler(void) __attribute__((interrupt("WCH-Interrupt-fast")));
void SysTick_Handler(void) {
    SysTick->SR = 0;
    g_tick_ms++;
}

void USART1_IRQHandler(void) __attribute__((interrupt("WCH-Interrupt-fast")));
void USART1_IRQHandler(void) {
    if (USART_GetITStatus(USART1, USART_IT_RXNE) != RESET) {
        uint8_t ch = (uint8_t)(USART_ReceiveData(USART1) & 0xFFU);
        (void)rx_ring_push(ch);
    }
}

/* ========================================================================== */
/* 六、二进制协议封包发送函数                                                  */
/* ========================================================================== */

static void proto_send_frame(uint8_t frame_type, const uint8_t *payload, uint8_t len) {
    uint8_t tx_buf[PROTO_MAX_PAYLOAD + 7U];
    if (len > PROTO_MAX_PAYLOAD) {
        return;
    }

    tx_buf[0] = PROTO_HDR_0;
    tx_buf[1] = PROTO_HDR_1;
    tx_buf[2] = frame_type;
    tx_buf[3] = len;

    if (len > 0U && payload != NULL) {
        memcpy(&tx_buf[4], payload, len);
    }

    /* CRC-8 校验范围严格覆盖 [frame_type, length, payload...] */
    tx_buf[4U + len] = crc8_smbus(&tx_buf[2], (uint16_t)(len + 2U));
    tx_buf[5U + len] = PROTO_TAIL_0;
    tx_buf[6U + len] = PROTO_TAIL_1;

    usart1_send_bytes(tx_buf, (uint16_t)(len + 7U));
}

static void proto_send_led_state(uint8_t led_on, uint8_t mode) {
    uint8_t payload[2] = { led_on, mode };
    proto_send_frame(FRAME_RSP_LED_STATE, payload, 2U);
}

static void proto_send_pong(uint32_t ping_id) {
    uint8_t payload[4];
    memcpy(payload, &ping_id, 4U); /* 小端序直接拷贝 */
    proto_send_frame(FRAME_RSP_PONG, payload, 4U);
}

static void proto_send_text_log(const char *msg) {
    size_t len = strlen(msg);
    if (len > PROTO_MAX_PAYLOAD) {
        len = PROTO_MAX_PAYLOAD;
    }
    proto_send_frame(FRAME_DATA_TEXT_LOG, (const uint8_t *)msg, (uint8_t)len);
}

static void send_sensor_4ch(float ch1_temp, float ch2_volt, float ch3_rpm, float ch4_custom) {
#if USE_CSV_MODE
    /* 兼容文本 CSV 模式：直接发送 ASCII 文本行，上位机 AUTO/CSV 模式均可自动绘图 */
    /* 提示：MRS / newlib-nano 下务必添加链接选项 `-u _printf_float`，或改用定点整数格式化 */
    char line[96];
    int n = snprintf(line, sizeof(line), "%.2f,%.3f,%.1f,%.2f\r\n",
                     (double)ch1_temp, (double)ch2_volt, (double)ch3_rpm, (double)ch4_custom);
    if (n > 0) {
        usart1_send_bytes((const uint8_t *)line, (uint16_t)n);
    }
#else
    /* 高可靠二进制帧 (25 Bytes): <Hffff，115200 bps(8N1) 下线耗时 ~2.17ms (~460Hz 理论上限) */
    uint8_t payload[18];
    uint16_t seq = g_sensor_seq++;
    memcpy(&payload[0],  &seq,        2U);
    memcpy(&payload[2],  &ch1_temp,   4U);
    memcpy(&payload[6],  &ch2_volt,   4U);
    memcpy(&payload[10], &ch3_rpm,    4U);
    memcpy(&payload[14], &ch4_custom, 4U);
    proto_send_frame(FRAME_DATA_SENSOR_4CH, payload, 18U);
#endif
}

/* ========================================================================== */
/* 七、接收协议解析状态机（支持任意断包、粘包与 CRC 错帧自动重同步）            */
/* ========================================================================== */

typedef enum {
    PARSE_WAIT_HDR0 = 0,
    PARSE_WAIT_HDR1,
    PARSE_READ_TYPE,
    PARSE_READ_LEN,
    PARSE_READ_PAYLOAD,
    PARSE_READ_CRC,
    PARSE_WAIT_TAIL0,
    PARSE_WAIT_TAIL1
} ParseState;

typedef struct {
    ParseState state;
    uint8_t    frame_type;
    uint8_t    length;
    uint8_t    index;
    uint8_t    crc_rx;
    uint8_t    body[2U + PROTO_MAX_PAYLOAD]; /* [0]=type, [1]=len, [2..]=payload，便于直接算 CRC */
} ProtoParser;

static ProtoParser g_parser = { PARSE_WAIT_HDR0, 0, 0, 0, 0, {0} };

static void proto_handle_command(uint8_t frame_type, const uint8_t *payload, uint8_t len) {
    char log_buf[80];

    switch (frame_type) {
    case FRAME_CMD_LED_CTRL:
        if (len == 2U) {
            uint8_t action = payload[0];
            uint8_t period_x10ms = payload[1];
            if (action == LED_ACT_OFF) {
                g_led_mode = LED_MODE_OFF;
                led_hw_set(0U);
            } else if (action == LED_ACT_ON) {
                g_led_mode = LED_MODE_ON;
                led_hw_set(1U);
            } else if (action == LED_ACT_TOGGLE) {
                led_hw_set(g_led_on ? 0U : 1U);
                g_led_mode = g_led_on ? LED_MODE_ON : LED_MODE_OFF;
            } else if (action == LED_ACT_BLINK) {
                uint32_t period_ms = (period_x10ms == 0U) ? 500U : ((uint32_t)period_x10ms * 10U);
                g_blink_half_period_ms = (period_ms >= 20U) ? (period_ms / 2U) : 10U;
                g_led_mode = LED_MODE_BLINK;
                g_last_blink_ms = g_tick_ms;
                led_hw_set(1U);
            }
            proto_send_led_state(g_led_on, g_led_mode);
            snprintf(log_buf, sizeof(log_buf), "[CH32] LED=%u Mode=%u", g_led_on, g_led_mode);
            proto_send_text_log(log_buf);
        }
        break;

    case FRAME_CMD_PING:
        if (len == 4U) {
            uint32_t ping_id = 0U;
            memcpy(&ping_id, payload, 4U);
            proto_send_pong(ping_id);
        }
        break;

    case FRAME_CMD_SET_RATE:
        if (len == 2U) {
            uint16_t rate = 0U;
            memcpy(&rate, payload, 2U);
            if (rate < 1U)    rate = 1U;
            if (rate > 1000U) rate = 1000U;
            g_sample_rate_hz = rate;
            g_sample_period_ms = (1000U / rate);
            if (g_sample_period_ms == 0U) {
                g_sample_period_ms = 1U;
            }
            snprintf(log_buf, sizeof(log_buf), "[CH32] SampleRate=%u Hz", g_sample_rate_hz);
            proto_send_text_log(log_buf);
        }
        break;

    default:
        break;
    }
}

static void proto_feed_byte(uint8_t b) {
    switch (g_parser.state) {
    case PARSE_WAIT_HDR0:
        if (b == PROTO_HDR_0) {
            g_parser.state = PARSE_WAIT_HDR1;
        }
        break;

    case PARSE_WAIT_HDR1:
        if (b == PROTO_HDR_1) {
            g_parser.state = PARSE_READ_TYPE;
        } else if (b != PROTO_HDR_0) {
            g_parser.state = PARSE_WAIT_HDR0;
        }
        break;

    case PARSE_READ_TYPE:
        g_parser.frame_type = b;
        g_parser.body[0] = b;
        g_parser.state = PARSE_READ_LEN;
        break;

    case PARSE_READ_LEN:
        if (b > PROTO_MAX_PAYLOAD) {
            g_parser.state = PARSE_WAIT_HDR0; /* 非法长度，立刻重同步 */
        } else {
            g_parser.length = b;
            g_parser.body[1] = b;
            g_parser.index = 0U;
            g_parser.state = (b == 0U) ? PARSE_READ_CRC : PARSE_READ_PAYLOAD;
        }
        break;

    case PARSE_READ_PAYLOAD:
        g_parser.body[2U + g_parser.index] = b;
        g_parser.index++;
        if (g_parser.index >= g_parser.length) {
            g_parser.state = PARSE_READ_CRC;
        }
        break;

    case PARSE_READ_CRC:
        g_parser.crc_rx = b;
        g_parser.state = PARSE_WAIT_TAIL0;
        break;

    case PARSE_WAIT_TAIL0:
        if (b == PROTO_TAIL_0) {
            g_parser.state = PARSE_WAIT_TAIL1;
        } else {
            g_parser.state = (b == PROTO_HDR_0) ? PARSE_WAIT_HDR1 : PARSE_WAIT_HDR0;
        }
        break;

    case PARSE_WAIT_TAIL1:
        if (b == PROTO_TAIL_1) {
            uint8_t crc_calc = crc8_smbus(g_parser.body, (uint16_t)(g_parser.length + 2U));
            if (crc_calc == g_parser.crc_rx) {
                proto_handle_command(g_parser.frame_type, &g_parser.body[2], g_parser.length);
            }
            g_parser.state = PARSE_WAIT_HDR0;
        } else {
            g_parser.state = (b == PROTO_HDR_0) ? PARSE_WAIT_HDR1 : PARSE_WAIT_HDR0;
        }
        break;
    }
}

/* ========================================================================== */
/* 八、传感器采集占位函数（默认生成演示波形，接真实传感器时替换此处即可）       */
/* ========================================================================== */

static void read_sensors(float *temp_c, float *voltage_v, float *rpm, float *custom_ch4) {
    /* 若已接真实 ADC/编码器，可替换为 ADC_GetConversionValue(ADC1) * 3.3f / 4095.0f */
    float t = (float)g_tick_ms * 0.001f;
    *temp_c     = 25.0f + 2.5f * sinf(0.5f * t) + (g_led_on ? 1.5f : 0.0f);
    *voltage_v  = 3.30f + 0.12f * sinf(3.14f * t);
    *rpm        = 1200.0f + 200.0f * sinf(1.2f * t);
    *custom_ch4 = (((g_tick_ms / 1000U) % 2U) == 0U) ? 2.0f : -2.0f;
}

/* ========================================================================== */
/* 九、主函数（非阻塞协作式调度：收包解析 + LED 闪烁 + 周期波形上报）           */
/* ========================================================================== */

int main(void) {
    NVIC_PriorityGroupConfig(NVIC_PriorityGroup_2);
    SystemCoreClockUpdate();

    led_gpio_init();
    usart1_init(UART_BAUDRATE);
    systick_1ms_init();

    proto_send_text_log("[CH32] UART Demo Ready (115200 8N1)");

    uint32_t last_sample_ms = g_tick_ms;

    while (1) {
        /* 1. 抽干串口接收环形缓冲区并送入协议状态机 */
        uint8_t rx_byte = 0U;
        while (rx_ring_pop(&rx_byte)) {
            proto_feed_byte(rx_byte);
        }

        uint32_t now = g_tick_ms;

        /* 2. 处理 LED BLINK 非阻塞定时翻转，并主动上报状态回执 */
        if (g_led_mode == LED_MODE_BLINK) {
            if ((uint32_t)(now - g_last_blink_ms) >= g_blink_half_period_ms) {
                g_last_blink_ms = now;
                led_hw_set(g_led_on ? 0U : 1U);
                proto_send_led_state(g_led_on, g_led_mode);
            }
        }

        /* 3. 按当前采样率周期上报 4 通道传感器数据 */
        if ((uint32_t)(now - last_sample_ms) >= g_sample_period_ms) {
            last_sample_ms = now;
            float ch1 = 0.0f, ch2 = 0.0f, ch3 = 0.0f, ch4 = 0.0f;
            read_sensors(&ch1, &ch2, &ch3, &ch4);
            send_sensor_4ch(ch1, ch2, ch3, ch4);
        }
    }
}
