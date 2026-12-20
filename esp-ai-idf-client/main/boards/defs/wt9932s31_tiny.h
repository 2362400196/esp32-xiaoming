/**
 * wt9932s31_tiny 板型定义
 *
 * Wireless-Tag WT9932S31-TINY（模组 WT0132S31-S1，ESP32-S31，16MB Flash，
 * 32MB 内置 PSRAM，双原生 USB：J2 全速 Serial/JTAG 烧录口 + J1 高速 OTG）
 * + ES8311 音频 + 1.54 寸 ST7789 240x240 LCD
 *
 * 引脚分配（来源：《WT9932S31-TINY 使用指南 V1.2》引脚表 + 42pin 排针图）
 * 原则：避开摄像头 FPC（后续扩展）、SD 卡（IO20-25）、WS2812（IO19）、
 *       UART0（IO58/59）、IO0（BOOT strap）；音频+屏幕全走左侧排针 IO2-IO14，
 *       右侧排针（IO0/IO22-25/IO35-45）与 IO15-18 全部留给摄像头扩展。
 *
 * | 功能            | GPIO | 说明                                        |
 * |-----------------|------|---------------------------------------------|
 * | 唤醒按键        | 61   | 板载 BOOT 键（按下接地）                    |
 * | I2S MCLK        | 2    | ES8311 MCLK                                 |
 * | I2S BCLK        | 3    | ES8311 SCLK                                 |
 * | I2S LRCK/WS     | 4    | ES8311 LRCK                                 |
 * | I2S SDIN (TX)   | 5    | ESP32 → ES8311 DSDIN（DAC/扬声器）          |
 * | I2S SDOUT (RX)  | 6    | ES8311 ASDOUT（ADC/麦克风）→ ESP32          |
 * | I2C SDA         | 7    | ES8311 CDATA（摄像头如需共享 I2C 也走此总线）|
 * | I2C SCL         | 8    | ES8311 CCLK                                 |
 * | LCD SPI CLK     | 9    | ST7789 SCL                                  |
 * | LCD SPI MOSI    | 10   | ST7789 MOSI/SDA                             |
 * | LCD SPI CS      | 11   | ST7789 CS                                   |
 * | LCD DC          | 12   | ST7789 DC/RS                                |
 * | LCD RST         | 13   | ST7789 RES                                  |
 * | LCD 背光        | 14   | LEDC PWM 调光                               |
 * | WS2812 氛围灯   | 19   | 板载，不复位到排针（状态灯扩展组件）        |
 *
 * 预留（本板型不占用）：
 * - 摄像头：FPC 座专用引脚（后续扩展用，可共享 IO7/IO8 的 I2C 总线）
 * - IO15/16/17/18 + 右侧排针 IO0/IO35-45：空闲
 * - IO20-25：板载 SD 卡座走线（1-bit 模式用 IO24/IO25/IO20，IO21-23 留 4 线扩展）
 */
/// @meta chip=esp32s31 vendor=wireless-tag series=wt9932s31_tiny
#pragma once

#include "boards/board_interface.h"

// 自定义 ES8311 引脚（必须在 include board_templates.h 之前）
#define ES8311_CFG_CUSTOM
static const es8311_config_t ES8311_CFG = {
    .i2c_port  = 0,
    .i2c_sda   = 7,
    .i2c_scl   = 8,
    .i2c_addr  = 0x18,
    .pa_pin    = -1,        // 无独立功放控制脚
    .mclk_pin  = 2,
    .mclk_freq = 4096000,   // 16000 * 256
};

#include "boards/defs/board_templates.h"
#include "boards/extras/extras_status_led.h"

// 板载 WS2812 氛围灯（DIN=IO19）：等待唤醒灭、聆听中蓝、说话中绿
static const status_led_config_t STATUS_LED_CFG = {
    .gpio        = 19,
    .brightness  = 24,
    .listening_r = 0,   .listening_g = 90,  .listening_b = 255,  // 蓝
    .speaking_r  = 0,   .speaking_g  = 255, .speaking_b = 90,    // 绿
};

static const board_extra_t STATUS_LED_EXTRA = {
    .type           = "status_led",
    .config         = &STATUS_LED_CFG,
    .init           = extras_status_led_init,
    .deinit         = extras_status_led_deinit,
    .handle_command = NULL,
    .on_event       = NULL,
};

static const board_config_t BOARD_CONFIG = {
    .name        = "wt9932s31_tiny",
    .description = "WT9932S31-TINY (ESP32-S31 + ES8311 + 1.54寸 LCD)",

    .wake_button_gpio = 61,     // 板载 BOOT 键
    // bck=3, ws=4, spk_tx=5, mic_rx=6
    BOARD_AUDIO_ES8311_CUSTOM(3, 4, 5, 6, &ES8311_CFG),
    // cs=11, dc=12, clk=9, mosi=10, 背光=14
    BOARD_DISPLAY_ST7789_240_BL(11, 12, 9, 10, 14),
    // 无电池检测、无音量按键
    BOARD_BATTERY_KEYS(-1, 0, -1, -1),
    // 板载 SD 卡座（4线走线，本板型用 1-bit：CLK=IO24 CMD=IO25 D0=IO20）
    // 是否插卡由运行时 sdcard_init() 挂载探测决定，未插卡自动退回无缓存模式
    BOARD_SD_CARD(24, 25, 20),
    BOARD_SERVICE_SELF_HOSTED(),
    // WS2812 氛围灯扩展（GPIO19）
    .extras = (const board_extra_t *const[]){ &STATUS_LED_EXTRA, NULL },
    // 1.54 寸 240x240 方形屏：视频不旋转，行为与旧固件完全一致
    BOARD_DISPLAY_ROTATE(0),
};
