/**
 * wt9932s31_tiny_2_8_lcd 板型定义
 *
 * Wireless-Tag WT9932S31-TINY + 2.8 寸 SPI TFT（240x320 竖屏，ST7789 类控制器）
 *
 * 与 wt9932s31_tiny 完全相同的一套硬件接线，只换屏幕：
 * | 功能            | GPIO | 说明                                        |
 * |-----------------|------|---------------------------------------------|
 * | LCD SPI CLK     | 9    | ST7789 SCL                                  |
 * | LCD SPI MOSI    | 10   | ST7789 MOSI/SDA                             |
 * | LCD SPI CS      | 11   | ST7789 CS                                   |
 * | LCD DC          | 12   | ST7789 DC/RS                                |
 * | LCD RST         | -1   | 驱动走软件复位                              |
 * | LCD 背光        | 14   | LEDC PWM 调光                               |
 *
 * 面板参数与 esp32s3_breadboard_2.8_lcd 用的是同一块 2.8 寸蓝板
 * （实测：240x320、**不需要** INVON，40MHz 更稳），因此 invert=false。
 * 若换成反相 IPS 面板（白底变黑底、颜色像底片），把 invert 改 true 重编。
 *
 * 音频/按键/SD/状态灯与 1.54 寸板型一致：ES8311 全双工、BOOT 唤醒、
 * 板载 SD（1-bit）、WS2812 状态灯。
 *
 * UI 侧按 s_screen_width/s_screen_height 自适应：这块板型整屏按 320x240 横屏
 * 使用（display_width=320、display_height=240、display_rotate=90），面板物理
 * 仍是 240x320 竖屏，由 flush 把内容转置后写屏。窄屏（240 宽）的布局逻辑
 * 在 320 宽下会多出横向空间，纵向少 80px，均由既有自适应代码吸收。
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
    .name        = "wt9932s31_tiny_2.8_lcd",
    .description = "WT9932S31-TINY (ESP32-S31 + ES8311 + 2.8寸 LCD 240x320)",

    .wake_button_gpio = 61,     // 板载 BOOT 键
    // bck=3, ws=4, spk_tx=5, mic_rx=6
    BOARD_AUDIO_ES8311_CUSTOM(3, 4, 5, 6, &ES8311_CFG),
    // cs=11, dc=12, clk=9, mosi=10, 背光=14；2.8 寸 240x320 不反相，40MHz
    // 整屏按横屏 320x240 用（面板物理仍是竖屏，靠 display_rotate=90 转置）
    BOARD_DISPLAY_ST7789_240X320_AS_LANDSCAPE_BL(11, 12, 9, 10, 14, false),
    // 无电池检测、无音量按键
    BOARD_BATTERY_KEYS(-1, 0, -1, -1),
    // 板载 SD 卡座（1-bit：CLK=IO24 CMD=IO25 D0=IO20）
    BOARD_SD_CARD(24, 25, 20),
    BOARD_SERVICE_SELF_HOSTED(),
    // WS2812 氛围灯扩展（GPIO19）
    .extras = (const board_extra_t *const[]){ &STATUS_LED_EXTRA, NULL },
    // 整屏横屏：AI 聊天界面/列表/弹窗/视频全部按 320x240 横向显示，顺时针 90°
    //（设备横过来、屏幕顶部朝左）。面板 MADCTL 始终 0x00，由 flush/直推把内容
    // 转置成竖屏 240x320 再写屏。看着是倒的就改 270（一行切换逆时针）。
    BOARD_DISPLAY_ROTATE(90),
};
